"""Download history in Vercel Blob, with conditional read/modify/write.

Control-plane requests follow vercel/storage's Blob SDK (API version 13).
Content reads use the store's delivery host, not the control-plane host.
Private reads bypass the CDN; ETags protect updates across function instances.
"""
import json
import logging
import os
import re
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request


def _env(*names, default=""):
    return next((os.environ[n].strip() for n in names
                 if os.environ.get(n, "").strip()), default)


BLOB_TOKEN = _env("NEW_READ_WRITE_TOKEN", "BLOB_READ_WRITE_TOKEN", "BLOB_TOKEN")
BLOB_STORE_ID = _env("NEW_STORE_ID", "BLOB_STORE_ID")
BLOB_BASE = _env("BLOB_BASE", default="https://vercel.com/api/blob").rstrip("/")
BLOB_ACCESS = _env("BLOB_ACCESS", default="private")
BLOB_KEY = "downloads.json"
MAX_RECORDS = 2000
MAX_ATTEMPTS = 5
_last = ContextVar("blob_health", default=(False, "no read yet"))
logger = logging.getLogger(__name__)


class StorageError(RuntimeError):
    pass


class Conflict(StorageError):
    pass


def enabled():
    return bool(BLOB_TOKEN)


def _store_id():
    if BLOB_ACCESS not in ("private", "public"):
        raise StorageError("BLOB_ACCESS must be private or public")
    match = re.fullmatch(r"vercel_blob_rw_([A-Za-z0-9]+)_.+", BLOB_TOKEN)
    embedded = match.group(1).lower() if match else ""
    configured = BLOB_STORE_ID.removeprefix("store_").lower()
    if embedded and configured and embedded != configured:
        raise StorageError("Blob token and NEW_STORE_ID/BLOB_STORE_ID refer to different stores")
    store_id = embedded or configured
    if not re.fullmatch(r"[a-z0-9]+", store_id):
        raise StorageError("Cannot identify Blob store; set NEW_STORE_ID or use a Vercel read/write token")
    if BLOB_TOKEN.startswith("rdt_"):
        raise StorageError("A read/write token is required, not a read-only token")
    return store_id


def _blob_url(key):
    return "https://%s.%s.blob.vercel-storage.com/%s" % (
        _store_id(), BLOB_ACCESS, urllib.parse.quote(key, safe="/"))


def _request(url, method, body=None, headers=None):
    hdr = {"Authorization": "Bearer " + BLOB_TOKEN}
    hdr.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read(), exc.headers
    except Exception as exc:
        # Do not expose request objects or credentials in API errors/logs.
        raise StorageError("Blob request failed (%s)" % type(exc).__name__) from None


def _error(operation, status, body):
    detail = " ".join(body.decode("utf-8", "replace").split())[:300]
    if BLOB_TOKEN:
        detail = detail.replace(BLOB_TOKEN, "[redacted]")
    return StorageError("%s returned HTTP %s: %s" % (operation, status, detail))


def _read(key):
    # cache=0 is Vercel's origin-read option for private stores. Public stores
    # can remain cached; the conditional write still prevents stale overwrites.
    query = "cache=0" if BLOB_ACCESS == "private" else "v=" + uuid.uuid4().hex
    status, body, headers = _request(_blob_url(key) + "?" + query, "GET")
    if status == 404:
        return None, None
    if status != 200:
        raise _error("read", status, body)
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        raise StorageError("Stored data is not valid JSON") from None
    etag = headers.get("ETag")
    if not etag:
        raise StorageError("Blob response has no ETag; refusing an unsafe update")
    return data, etag


def _put(key, data, etag=None):
    headers = {"x-api-version": "13", "x-vercel-blob-store-id": _store_id(),
               "x-vercel-blob-access": BLOB_ACCESS,
               "x-add-random-suffix": "0", "x-allow-overwrite": "1" if etag else "0",
               "x-cache-control-max-age": "60", "x-content-type": "application/json",
               "Content-Type": "application/json"}
    if etag:
        headers["x-if-match"] = etag
    url = BLOB_BASE + "/?" + urllib.parse.urlencode({"pathname": key})
    status, body, _ = _request(url, "PUT", json.dumps(data, ensure_ascii=False).encode(), headers)
    try:
        result = json.loads(body)
    except (ValueError, UnicodeError):
        result = {}
    error = result.get("error", {}) if isinstance(result, dict) else {}
    code = error.get("code", "") if isinstance(error, dict) else ""
    # Existing-blob errors use bad_request in the Blob API. This also handles
    # two workers both observing a missing file before the first creation.
    exists = not etag and status == 400 and "already exists" in str(error).lower()
    if status in (409, 412) or code == "precondition_failed" or exists:
        raise Conflict("History changed while saving")
    if status not in (200, 201):
        raise _error("write", status, body)


def _delete(key):
    status, body, _ = _request(BLOB_BASE + "/delete", "POST",
        json.dumps({"urls": [_blob_url(key)]}).encode(),
        {"Content-Type": "application/json", "x-api-version": "13",
         "x-vercel-blob-store-id": _store_id()})
    if status not in (200, 204):
        raise _error("delete", status, body)


def _records():
    records, etag = _read(BLOB_KEY)
    if records is None and etag is None:
        return [], None
    if not isinstance(records, list) or any(
            not isinstance(r, dict) or not isinstance(r.get("url"), str) for r in records):
        raise StorageError("Stored data is not a valid download list")
    return records, etag


def load_records():
    if not enabled():
        return []
    try:
        records, _ = _records()
        _last.set((True, "read OK"))
        return records
    except StorageError as exc:
        _last.set((False, str(exc)))
        raise


def upsert(records, rec):
    return ([rec] + [r for r in records if r.get("url") != rec.get("url")])[:MAX_RECORDS]


def _update(transform):
    if not enabled():
        return False
    try:
        for attempt in range(MAX_ATTEMPTS):
            records, etag = _records()  # Failed reads never become an empty history.
            try:
                _put(BLOB_KEY, transform(records), etag)
                _last.set((True, "write OK"))
                return True
            except Conflict:
                if attempt == MAX_ATTEMPTS - 1:
                    raise StorageError("History is busy; could not save after conflict retries")
                time.sleep(0.05 * (attempt + 1))
    except StorageError as exc:
        _last.set((False, str(exc)))
        logger.warning("Download history: %s", exc)
        return False


def log_download(url, title="", thumb="", site="", vid_id=""):
    if not url:
        return False
    rec = {"url": url, "title": title or "", "thumb": thumb or "",
           "site": site or "", "id": vid_id or "",
           "added_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return _update(lambda records: upsert(records, rec))


def list_downloads():
    return load_records()


def clear_downloads():
    return _update(lambda records: [])


def health():
    if not enabled():
        return {"ok": False, "enabled": False,
                "detail": "no read/write token set (NEW_READ_WRITE_TOKEN)", "url": ""}
    ok, detail = _last.get()
    return {"ok": ok, "enabled": True, "detail": detail}


def ping():
    if not enabled():
        return health()
    key = "__vdownload_ping__/" + uuid.uuid4().hex + ".json"
    payload = {"nonce": uuid.uuid4().hex}
    created = False
    problem = None
    try:
        _put(key, payload)
        created = True
        actual, etag = _read(key)
        if actual != payload:
            raise StorageError("Storage test read did not match the written data")
        payload["updated"] = True
        _put(key, payload, etag)
        actual, _ = _read(key)
        if actual != payload:
            raise StorageError("Storage test read did not match the updated data")
    except StorageError as exc:
        problem = str(exc)
    finally:
        if created:
            try:
                _delete(key)
            except StorageError as exc:
                problem = (problem + "; " if problem else "") + str(exc)
    return {"ok": problem is None, "detail": problem or "write + read + update + delete OK"}


if __name__ == "__main__":
    print(json.dumps(ping()))
