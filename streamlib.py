"""Stream resolution for vdownload (Vercel).

Ported from pdownload/gui.py: resolves a video *page* URL to a URL the browser
can consume directly (a progressive MP4 file or an HLS playlist) via a cheap
yt-dlp probe (no download), with the custom site extractors registered.
"""
import time
import threading
import urllib.parse
from collections import OrderedDict

import yt_dlp
import download as dl


class StreamCache:
    """Tiny in-memory LRU cache of resolved stream URLs. A yt-dlp probe is not
    free, so repeat requests for the same video (within a warm function
    instance) reuse the result."""

    def __init__(self, max_items: int = 50):
        self.max = max_items
        self._d: "OrderedDict[str, dict]" = OrderedDict()
        self.lock = threading.Lock()

    def get(self, url: str):
        with self.lock:
            hit = self._d.get(url)
            if hit:
                self._d.move_to_end(url)
            return hit

    def put(self, url: str, val: dict) -> None:
        with self.lock:
            self._d[url] = val
            self._d.move_to_end(url)
            while len(self._d) > self.max:
                self._d.popitem(last=False)


STREAMS = StreamCache()


# yt-dlp intermittently gets a page with no extractable formats (an age-gate /
# A-B variant / a cold CDN edge serving a different player). Those clear on
# retry, so we treat a handful of failure signatures as transient and try again.
_RETRYABLE_HINTS = (
    "no video formats found",
    "urlopen error", "timed out", "timeout",
    "502 bad gateway", "503 service unavailable", "504 gateway",
    "temporary failure in name resolution", "connection reset",
)


def _retryable(e: Exception) -> bool:
    s = str(e).lower()
    return any(h in s for h in _RETRYABLE_HINTS)


def _friendly_error(e: Exception) -> str:
    s = str(e).strip()
    if "No video formats found" in s:
        return ("could not read the video page: no playable format was found. This is "
                "often temporary (the site served an age-gate or variant page) or the "
                "video is premium / region-locked / removed -- try again, or use the "
                "Download button.")
    return f"could not read the video page: {type(e).__name__}: {s[:240]}"


def _stream_headers(referer: str) -> dict:
    rp = urllib.parse.urlparse(referer)
    return {"User-Agent": dl.UA, "Accept-Language": "en-US,en;q=0.9",
            "Referer": referer, "Origin": f"{rp.scheme}://{rp.netloc}"}


def _probe(url: str, referer: str, download: bool, extra: dict):
    """Run a yt-dlp probe with browser-like headers (the site's Referer/Origin)
    and a couple of retries for the transient 'no formats' / network cases."""
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "http_headers": _stream_headers(referer or url)}
    opts.update(extra)
    last_err = None
    for attempt in range(3):
        try:
            with yt_dlp.YoutubeDL(opts) as y:
                dl._register_custom_ie(y, dl.PornZogIE)
                dl._register_custom_ie(y, dl.XmateurIE)
                return y.extract_info(url, download=download) or {}
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < 2 and _retryable(e):
                time.sleep(1 + attempt)
            else:
                break
    raise last_err


def resolve_stream(url: str, referer: str = "") -> dict:
    """Resolve a video page URL to a URL the browser can feed straight to a
    <video> element / download: a progressive file (MP4/...) or an HLS
    playlist. Returns {"url", "ext", "title", "hls"} or {"error": ...}."""
    hit = STREAMS.get(url)
    if hit is not None:
        return hit
    try:
        info = _probe(url, referer, download=False,
                      extra={"skip_download": True, "format": "best"})
    except Exception as e:
        return {"error": _friendly_error(e)}
    surl = info.get("url") or ""
    ext = (info.get("ext") or "").lower()
    if not surl:  # fall back to the highest-quality single (video+audio) file
        best_h = -1
        for f in info.get("formats") or []:
            if f.get("url") and f.get("vcodec") not in (None, "none") \
                    and f.get("acodec") not in (None, "none"):
                h = f.get("height") or 0
                if h >= best_h:
                    surl, ext, best_h = f["url"], (f.get("ext") or "").lower(), h
    if not surl:
        return {"error": "no playable stream found for this video"}
    hls = ext == "m3u8" or "m3u8" in surl
    res = {"url": surl, "ext": ext, "title": info.get("title") or "", "hls": hls}
    STREAMS.put(url, res)
    return res


def download_video(url: str, referer: str, outdir: str):
    """Download a video page's media to a single file under `outdir` using
    yt-dlp. Unlike a raw proxy (which for HLS is only a tiny .m3u8 playlist),
    this fetches *all* HLS segments and concatenates them -- or grabs the
    progressive MP4 -- so the caller gets one real, playable file.
    Returns (filepath, ext) or raises on failure.

    ffmpeg (if present) enables merging/remuxing DASH; otherwise we prefer a
    single-file format (progressive MP4 or an HLS variant) so no external
    binary is required on the deploy host."""
    import os
    import glob
    import shutil
    has_ffmpeg = shutil.which("ffmpeg") is not None
    fmt = "bv*+ba/b" if has_ffmpeg else "b/bv*/ba"
    info = _probe(url, referer, download=True, extra={
        "format": fmt,
        "outtmpl": os.path.join(outdir, "%(id)s.%(ext)s"),
        "noprogress": True,
        "retries": 3, "fragment_retries": 3,
        "overwrites": True,
    })
    fd = info.get("requested_downloads") or []
    filepath = fd[0].get("filepath") if fd else None
    ext = (fd[0].get("ext") or "") if fd else ""
    if not filepath or not os.path.exists(filepath):
        allf = sorted(glob.glob(os.path.join(outdir, "*")))
        filepath = allf[0] if allf else None
        ext = os.path.splitext(filepath or "")[1].lstrip(".")
    if not filepath or not ext:
        raise FileNotFoundError("yt-dlp produced no output file")
    return filepath, ext
