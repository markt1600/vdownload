"""Download log persistence for vdownload (Vercel Blob).

Every video the user downloads is recorded (its page URL + a little metadata)
so the admin view can list them and re-download them later. The whole log is
stored as a single JSON document in a Vercel Blob store, called through its
REST API (no extra dependency -- just urllib). When no BLOB_READ_WRITE_TOKEN
is configured the store is a graceful no-op, so the rest of the site keeps
working.

Vercel Blob REST API used here (private store, read/write token):
    PUT https://blob.vercel-storage.com/<key>   upload / overwrite
    GET https://blob.vercel-storage.com/<key>   download; 404 when missing
both with an `Authorization: Bearer <BLOB_READ_WRITE_TOKEN>` header.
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


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _request(method: str, body: bytes = None):
    headers = {"Authorization": "Bearer " + BLOB_TOKEN}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BLOB_BASE + "/" + BLOB_KEY, data=body,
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
        status, data = _request("GET")
    except Exception:
        return []
    if status == 404:
        return []
    if status != 200:
        return []
    try:
        arr = json.loads(data.decode("utf-8") or "[]")
    except Exception:
        return []
    return arr if isinstance(arr, list) else []


def save_records(records: list) -> bool:
    if not enabled():
        return True
    body = json.dumps(records, ensure_ascii=False).encode("utf-8")
    try:
        status, _ = _request("PUT", body)
    except Exception:
        return False
    return status in (200, 201)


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