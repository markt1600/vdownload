"""Stream resolution for vdownload (Vercel).

Ported from pdownload/gui.py: resolves a video *page* URL to a URL the browser
can consume directly (a progressive MP4 file or an HLS playlist) via a cheap
yt-dlp probe (no download), with the custom site extractors registered.
"""
import threading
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


def resolve_stream(url: str) -> dict:
    """Resolve a video page URL to a URL the browser can feed straight to a
    <video> element / download: a progressive file (MP4/...) or an HLS
    playlist. Returns {"url", "ext", "title", "hls"} or {"error": ...}."""
    hit = STREAMS.get(url)
    if hit is not None:
        return hit
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "skip_download": True, "format": "best"}
    try:
        with yt_dlp.YoutubeDL(opts) as y:
            dl._register_custom_ie(y, dl.PornZogIE)
            dl._register_custom_ie(y, dl.XmateurIE)
            info = y.extract_info(url, download=False) or {}
    except Exception as e:
        return {"error": f"could not read the video page: {type(e).__name__}: {e}"}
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
    import urllib.parse
    headers = {"User-Agent": dl.UA, "Accept-Language": "en-US,en;q=0.9"}
    if referer:
        rp = urllib.parse.urlparse(referer)
        headers["Referer"] = referer
        headers["Origin"] = f"{rp.scheme}://{rp.netloc}"
    has_ffmpeg = shutil.which("ffmpeg") is not None
    fmt = "bv*+ba/b" if has_ffmpeg else "b/bv*/ba"
    opts = {
        "format": fmt,
        "outtmpl": os.path.join(outdir, "%(id)s.%(ext)s"),
        "quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True,
        "http_headers": headers,
        "retries": 3, "fragment_retries": 3,
        "overwrites": True,
    }
    with yt_dlp.YoutubeDL(opts) as y:
        dl._register_custom_ie(y, dl.PornZogIE)
        dl._register_custom_ie(y, dl.XmateurIE)
        info = y.extract_info(url, download=True) or {}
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
