"""Download log persistence for vdownload (Vercel Blob).

Every video the user downloads is recorded (its page URL + a little metadata)
so the admin view can list them and re-download them later. The whole log is
stored as a single JSON document in a Vercel Blob store, called through its
REST API (no extra dependency -- just urllib). When no BLOB_READ_WRITE_TOKEN
is configured the store is a graceful no-op, so the rest of the site keeps
working.

Vercel Blob REST API used here (private store, read/write token):
    PUT    https://blob.vercel-storage.com/<key>   upload / overwrite
    GET    https://blob.vercel-storage.com/<key>   download; 404 when missing
    DELETE https://blob.vercel-storage.com/<key>   remove
all with an `Authorization: Bearer <BLOB_READ_WRITE_TOKEN>` header.

Failures from the read/write calls are captured in `health()` so the admin UI
can explain why the list is empty (e.g. HTTP 403 means the token is wrong or is
not a read/write token).
"""
import os
import json
from datetime import datetime, timezone

import urllib.request
import urllib.error

BLOB_TOKEN = (os.environ.get("BLOB_READ_WRITE_TOKEN")
              or os.environ.get("BLOB_TOKEN") or "").strip()
# Overridable for local testing (e.g. point at a mock server).
BLOB_BASE = os.environ.get("BLOB_BASE", "https://blob.vercel-storage.com").rstrip("/")
BLOB_KEY = "downloads.json"
MAX_RECORDS = 2000   # safety cap so the store can't grow without bound


def enabled() -> bool:
    return bool(BLOB_TOKEN)


# Result of the most recent blob read/write, so failures aren't silent.
_last = {"ok": None, "detail": ""}


def _set_last(ok, detail):
    _last["ok"] = bool(ok)
    _last["detail"] = detail


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _request(key: str, method: str, body: bytes = None):
    headers = {"Authorization": "Bearer " + BLOB_TOKEN}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BLOB_BASE + "/" + key, data=body,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def load_records() -> list:
    if not enabled():
        return []
    try:
        status, data = _request(BLOB_KEY, "GET")
    except Exception as e:
        _set_last(False, "read error: %s: %s" % (type(e).__name__, e))
        return []
    if status == 404:
        _set_last(True, "read OK (empty)")
        return []
    if status != 200:
        _set_last(False, "read returned HTTP %s" % status)
        return []
    _set_last(True, "read OK")
    try:
        arr = json.loads(data.decode("utf-8") or "[]")
    except Exception:
        _set_last(False, "stored data is not a JSON list")
        return []
    return arr if isinstance(arr, list) else []


def save_records(records: list) -> bool:
    if not enabled():
        return True
    body = json.dumps(records, ensure_ascii=False).encode("utf-8")
    try:
        status, _ = _request(BLOB_KEY, "PUT", body)
    except Exception as e:
        _set_last(False, "write error: %s: %s" % (type(e).__name__, e))
        return False
    if status in (200, 201):
        _set_last(True, "write OK")
        return True
    _set_last(False, "write returned HTTP %s" % status)
    return False


def upsert(records: list, rec: dict) -> list:
    """Return a new list with `rec` added/updated (keyed by url), most recent
    first, capped at MAX_RECORDS. Pure (no I/O) so it's easy to test."""
    out = [r for r in records if r.get("url") != rec.get("url")]
    out.insert(0, rec)
    return out[:MAX_RECORDS]


def log_download(url: str, title: str = "", thumb: str = "",
                 site: str = "", vid_id: str = "") -> None:
    """Record a downloaded video. Best-effort: never raises."""
    if not enabled() or not url:
        return
    try:
        rec = {"url": url, "title": title or "", "thumb": thumb or "",
               "site": site or "", "id": vid_id or "", "added_at": _now_iso()}
        save_records(upsert(load_records(), rec))
    except Exception:
        pass


def list_downloads() -> list:
    return load_records()


def clear_downloads() -> bool:
    if not enabled():
        return False
    return save_records([])


def health() -> dict:
    """Report the most recent read result. The admin list performs a read first,
    so by the time this is called there is a fresh result to surface."""
    if not enabled():
        return {"ok": False, "enabled": False,
                "detail": "no BLOB_READ_WRITE_TOKEN set", "url": ""}
    return {"ok": bool(_last["ok"]), "enabled": True,
            "detail": _last["detail"] or "no read yet",
            "url": BLOB_BASE + "/" + BLOB_KEY}


def ping() -> dict:
    """A real write -> read -> delete round trip on a throwaway key. The admin
    "Test storage" button uses it to prove both directions actually work."""
    if not enabled():
        return {"ok": False, "detail": "no BLOB_READ_WRITE_TOKEN set", "url": ""}
    key = "__vdownload_ping__"
    try:
        status, _ = _request(key, "PUT", json.dumps({"t": _now_iso()}).encode())
    except Exception as e:
        return {"ok": False, "detail": "write error: %s: %s" % (type(e).__name__, e),
                "url": BLOB_BASE}
    if status not in (200, 201):
        return {"ok": False, "detail": "write returned HTTP %s" % status,
                "url": BLOB_BASE}
    try:
        status2, _ = _request(key, "GET")
    except Exception as e:
        return {"ok": False, "detail": "read error after write: %s: %s" % (type(e).__name__, e),
                "url": BLOB_BASE}
    if status2 != 200:
        return {"ok": False, "detail": "write HTTP %s but read HTTP %s" % (status, status2),
                "url": BLOB_BASE}
    try:
        _request(key, "DELETE")
    except Exception:
        pass
    return {"ok": True, "detail": "write + read OK",
            "url": BLOB_BASE + "/" + BLOB_KEY}