#!/usr/bin/env python3
"""
pdownload — download a video from a supported site (xvideos, xhamster,
pornhub, youjizz, tnaflix, pornzog, redtube, youporn, eporner, drtuber,
spankbang, xmateur, or youtube) as a verified MP4.

Usage:
    python download.py <url> [url ...]
    python download.py --site pornhub --search "query" --count 5 [--pool 120] [--min-duration 10min]
    python download.py --out "C:\\pdownload" <url>
    python download.py --ffmpeg "C:\\path\\to\\bin" <url>

Search mode: fetches search results on the chosen site (--site, default
xvideos) up to --pool results, ranks them by view count, and downloads the
top --count videos that are not already in the output folder. For direct
URLs the site is detected from the URL automatically.

How it works:
    * Visits the page with yt-dlp's extractor for that site (xvideos,
      xhamster, pornhub, youjizz or tnaflix; pornzog uses a built-in bridge
      extractor, see below) and downloads *only* the video stream — no
      browser is involved, so there is no ad layer to wait for and no way
      for an ad to end up in the file.
    * Every download is verified before it lands in the output folder:
      - the file must be a sane size,
      - ffprobe must confirm what container it actually is,
      - its duration must match what the site advertises (catches
        truncated / partial downloads).
    * If the stream arrives in another container (HLS/TS, WebM, ...), it is
      remuxed to MP4 with `ffmpeg -c copy` (lossless, fast). A full
      re-encode is only used if the remux fails.
    * Verified files are moved to <out> as "<title> [<id>].mp4". The output
      folder only ever contains valid MP4 files; staging happens in
      <out>\\_staging and is cleaned up afterwards.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from html import unescape as html_unescape
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import yt_dlp
except ImportError:
    sys.exit("yt-dlp is not installed. Run:  pip install -r requirements.txt")

DEFAULT_OUT = Path(r"C:\pdownload")
MIN_BYTES = 100 * 1024  # a real video is bigger than this; smaller = truncated


# ----------------------------------------------------------------- ffmpeg tools

def find_bin_dir(explicit: str | None) -> Path:
    """Locate the directory that contains both ffmpeg.exe and ffprobe.exe."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    if os.environ.get("PDL_FFMPEG_BIN"):
        candidates.append(Path(os.environ["PDL_FFMPEG_BIN"]))
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    if local:
        candidates.append(local / "Microsoft" / "WinGet" / "Links")
        packages = local / "Microsoft" / "WinGet" / "Packages"
        if packages.is_dir():
            for p in packages.glob("*ffmpeg*"):
                for exe in p.rglob("ffmpeg.exe"):
                    candidates.append(exe.parent)
        candidates.append(local / "scoop" / "shims")
    candidates += [Path(r"C:\ProgramData\chocolatey\bin"), Path(r"C:\ffmpeg\bin")]
    for c in candidates:
        if (c / "ffmpeg.exe").exists() and (c / "ffprobe.exe").exists():
            return c
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return Path(shutil.which("ffmpeg")).parent
    raise SystemExit(
        "Could not find ffmpeg + ffprobe. Install one of:\n"
        "    winget install Gyan.FFmpeg\n    scoop install ffmpeg\n"
        'or point at their bin dir:  --ffmpeg "C:\\path\\to\\bin"'
    )


def probe(path: Path, ffprobe: Path) -> dict:
    out = subprocess.run(
        [str(ffprobe), "-v", "error",
         "-show_entries", "format=format_name,duration,size",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    fmt = json.loads(out).get("format", {})
    return {
        "format_name": fmt.get("format_name", ""),
        "duration": float(fmt.get("duration") or 0.0),
        "size": int(fmt.get("size") or 0),
    }


def is_mp4_container(format_name: str) -> bool:
    # ffprobe reports "mov,mp4,m4a,3gp,3g2,mj2" for every MP4-family file.
    return bool({p.strip() for p in format_name.split(",")} & {"mov", "mp4", "m4a", "3gp", "3g2"})


def to_mp4(src: Path, dst: Path, ffmpeg: Path) -> str:
    """Remux (or re-encode if that fails) src to an MP4 at dst."""
    base = [str(ffmpeg), "-y", "-v", "error", "-i", str(src)]
    try:
        subprocess.run(base + ["-c", "copy", "-f", "mp4", str(dst)],
                       check=True, capture_output=True, text=True)
        return "remuxed to MP4 (lossless, -c copy)"
    except subprocess.CalledProcessError:
        subprocess.run(
            base + ["-c:v", "libx264", "-crf", "18", "-preset", "medium",
                    "-c:a", "aac", "-b:a", "192k", "-f", "mp4", str(dst)],
            check=True, capture_output=True, text=True)
        return "re-encoded to MP4 (libx264/aac)"


# ----------------------------------------------------------------------- misc

def fmt_dur(seconds: float) -> str:
    s = int(round(seconds or 0))
    return f"{s // 60}:{s % 60:02d}"


def safe_name(title: str, video_id: str) -> str:
    t = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff]", "", title or "")
    t = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", t)
    t = re.sub(r"\s+", " ", t).strip().rstrip(".")
    t = t[:90].rstrip()
    return f"{t} [{video_id}]" if t else f"video [{video_id}]"


def extract_thumb(frag: str) -> str:
    """Pick the best thumbnail URL out of a result-card HTML fragment.

    The cards lazy-load their images: src holds a placeholder gif and the
    real URL sits in a data-* attribute — those win over src.
    Protocol-relative (//host/...) URLs are made absolute. '' when nothing
    usable is found."""
    for tag in re.findall(r"<img\b[^>]*>", frag):
        for attr in ("data-original", "data-src", "data-lazy-src", "data-lazyload", "src"):
            m = re.search(attr + r'="([^"]+)"', tag)
            if not m:
                continue
            url = m.group(1).strip()
            if url.startswith("//"):
                url = "https:" + url
            if url.startswith("data:"):
                break  # placeholder — try the next tag
            if attr == "src" and url.split("?", 1)[0].lower().endswith(".gif"):
                break  # placeholder gif
            return url
    return ""


def already_downloaded(out_dir: Path, video_id: str) -> bool:
    """True when "<...> [<id>].mp4" is already in the output folder."""
    if not video_id:
        return False
    try:
        return any(f.name.endswith(f"[{video_id}].mp4") for f in out_dir.iterdir() if f.is_file())
    except OSError:
        return False


def progress_hook(d: dict) -> None:
    if d["status"] == "downloading":
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        got = d.get("downloaded_bytes", 0)
        pct = (got / total * 100) if total else 0.0
        speed = d.get("speed")
        sp = f"{speed / 1024 / 1024:.2f} MB/s" if speed else "?"
        sys.stdout.write(f"\r    downloading {pct:5.1f}%  {sp:<12} ")
        sys.stdout.flush()
    elif d["status"] == "finished":
        sys.stdout.write("\r    download finished — processing (merge/remux)...\n")


# --------------------------------------------------------------------- download

def download_one(url: str, out_dir: Path, ffbin: Path, keep_orig: bool,
                 hook=None) -> Path | None:
    """Download + verify one video. Returns the final file path, or None on
    failure. `hook`, when given, replaces the console progress hook (it is
    the GUI's way of drawing the progress bar)."""
    ffmpeg, ffprobe = ffbin / "ffmpeg.exe", ffbin / "ffprobe.exe"
    stage_root = out_dir / "_staging"
    stage_root.mkdir(parents=True, exist_ok=True)

    ydl_opts = {
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "ffmpeg_location": str(ffbin),
        "retries": 3,
        "outtmpl": str(stage_root / "%(id)s" / "%(title).90s [%(id)s].%(ext)s"),
        "progress_hooks": [hook or progress_hook],
    }

    t0 = time.time()
    with yt_dlp.YoutubeDL(ydl_opts) as y:
        _register_custom_ie(y, PornZogIE)  # pornzog has no upstream extractor
        _register_custom_ie(y, XmateurIE)  # xmateur has no upstream extractor
        info = y.extract_info(url, download=True)
    if not info:
        print("    FAIL: page returned no video info")
        return None

    title = info.get("title") or "?"
    vid = info.get("id") or "?"
    dur = float(info.get("duration") or 0.0)
    views = info.get("view_count")
    site = site_from_url(url) or urllib.parse.urlparse(url).netloc
    print(f"\n=== {title}   [{site}]")
    print(f"    id: {vid}    duration: {fmt_dur(dur)}    views: {views}")

    stage = stage_root / vid
    files = [p for p in stage.iterdir() if p.is_file()] if stage.is_dir() else []
    if not files:
        print("    FAIL: no file produced")
        return None
    src = max(files, key=lambda p: p.stat().st_size)
    if len(files) > 1:
        print(f"    note: {len(files)} files in staging, using the largest: {src.name}")

    # -- verify ----------------------------------------------------------------
    ok = True
    size = src.stat().st_size
    if size < MIN_BYTES:
        print(f"    FAIL: file too small ({size / 1024:.0f} KB) — truncated download?")
        ok = False

    meta = probe(src, ffprobe)
    print(f"    container: {meta['format_name']}    probed duration: {fmt_dur(meta['duration'])}"
          f"    size: {size / 1024 / 1024:.1f} MB")

    if not is_mp4_container(meta["format_name"]):
        dst = src.with_suffix(".mp4")
        print(f"    not an MP4 container — {to_mp4(src, dst, ffmpeg)}")
        if not keep_orig:
            src.unlink()
        src, meta = dst, probe(dst, ffprobe)
        if not is_mp4_container(meta["format_name"]):
            print(f"    FAIL: still not MP4 after conversion ({meta['format_name']})")
            ok = False

    if dur > 0:
        drift = abs(meta["duration"] - dur)
        if drift > max(5.0, dur * 0.05):
            print(f"    FAIL: duration mismatch — site says {fmt_dur(dur)}, "
                  f"file has {fmt_dur(meta['duration'])}")
            ok = False

    if not ok:
        print(f"    FAIL: leaving staging file for inspection: {src}")
        return None

    # -- move to the output folder ---------------------------------------------
    final = out_dir / (safe_name(title, vid) + ".mp4")
    n = 2
    while final.exists():
        final = out_dir / f"{safe_name(title, vid)} ({n}).mp4"
        n += 1
    shutil.move(str(src), str(final))
    shutil.rmtree(stage, ignore_errors=True)

    final_meta = probe(final, ffprobe)
    print(f"    OK  ->  {final}")
    print(f"        {final.stat().st_size / 1024 / 1024:.1f} MB, {fmt_dur(final_meta['duration'])},"
          f" {final_meta['format_name']}, in {time.time() - t0:.0f}s")
    return final


# ---------------------------------------------------------------------- search

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def http_get(url: str) -> str:
    # Retry a few times with a back-off: the sites rate-limit bursts of
    # requests (often as a spurious 404 or an SSL reset / 302 to a soft-fail
    # page), and the "all sites" search fires a burst. A browser-like Referer
    # header reduces throttling. A persistent failure still raises after the
    # last attempt.
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    headers = {
        "User-Agent": UA,
        "Referer": origin + "/",
        "Accept-Language": "en-US,en;q=0.9",
    }
    last = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers=headers)
            return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            if attempt < 4:
                time.sleep(1.5 * (attempt + 1))
    raise last


def parse_view_count(s: str) -> int:
    m = re.match(r"([\d.,]+)\s*([kKmM]?)$", (s or "").strip())
    if not m:
        return 0
    n = float(m.group(1).replace(",", ""))
    return int(n * {"k": 1e3, "K": 1e3, "m": 1e6, "M": 1e6}.get(m.group(2), 1))


def duration_seconds(s: str) -> int:
    """'10:23' -> 623, '1:10:23' -> 4223, '31 min' -> 1860, '1 hour 5 min' -> 3900.

    Note: xvideos shows durations as M:SS normally, but switches to rounded
    'NN min' / 'N hour' strings on filter pages (durf=...), so both forms are
    handled. Anything unparseable -> 0.
    """
    s = (s or "").strip().lower()
    if not s:
        return 0
    if ":" in s:
        try:
            parts = [int(p) for p in s.split(":") if p != ""]
        except ValueError:
            return 0
        total = 0
        for n in parts:
            total = total * 60 + n
        return total
    total = 0
    for m in re.finditer(r"(\d+)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", s):
        unit = m.group(2)[0]
        total += int(m.group(1)) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total


# Duration-floor values accepted by --min-duration (xvideos' "Videos longer
# than" dropdown). Only xvideos applies this server-side (durf=<value>_more);
# on the other sites the same floor is enforced client-side on the parsed
# durations in search_and_download.
DURF_VALUES = ("10min", "15min", "17min", "20min", "30min", "45min", "1hour")


def min_duration_seconds(label: str) -> int:
    if label.endswith("hour"):
        return int(label[: -len("hour")]) * 3600
    return int(label[: -len("min")]) * 60


# ------------------------------------------------------------- site backends
# Each site knows how to build a search URL and how to parse one results
# page into a list of {"id", "url", "title", "duration" (display string),
# "duration_s" (int seconds, 0 = unknown), "views" (int), "thumb" (thumbnail
# URL, '' = unknown)}. Ranking by views and the client-side duration floor
# are then applied once, identically, for every site.

_XV_ITEM_RE = re.compile(r'href="(/video\.([a-z0-9]+)/[^"]*)"\s+title="([^"]*)"')


def _xv_search_url(query: str, page: int, min_dur: str | None) -> str:
    url = "https://www.xvideos.com/?k=" + urllib.parse.quote(query) + "&sort=views"
    if min_dur:
        url += f"&durf={min_dur}_more"
    return url + (f"&p={page}" if page else "")


def _xv_relevance_url(query: str, page: int, min_dur: str | None) -> str:
    # xvideos' best-match order is its default (i.e. no sort=views).
    url = "https://www.xvideos.com/?k=" + urllib.parse.quote(query)
    if min_dur:
        url += f"&durf={min_dur}_more"
    return url + (f"&p={page}" if page else "")


def _xv_parse_items(html: str) -> list[dict]:
    """Extract id/title/duration/views/thumbnail from one xvideos results
    page. The thumbnail <img> sits *before* the title link inside each card
    (and lazy-loads its data-src), so it is looked up in the HTML right in
    front of the match."""
    items = []
    for m in _XV_ITEM_RE.finditer(html):
        chunk = html[m.end():m.end() + 700]
        d = re.search(r'class="duration">([^<]+)<', chunk)
        v = re.search(r'-\s*</span>\s*([\d.,]+[kKmM]?)\s*<span class="sprfluous">Views', chunk)
        back = html[max(0, m.start() - 3000):m.start()]
        i = back.rfind("<img")
        items.append({
            "id": m.group(2),
            "url": "https://www.xvideos.com" + m.group(1),
            "title": m.group(3),
            "duration": d.group(1).strip() if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": parse_view_count(v.group(1) if v else ""),
            "thumb": extract_thumb(back[i:]) if i >= 0 else "",
        })
    return items


def _xh_search_url(query: str, page: int, min_dur: str | None) -> str:
    url = "https://www.xhamster.com/search?search_text=" + urllib.parse.quote(query) + "&order_by=views"
    return url + (f"&page={page + 1}" if page else "")


def _xh_relevance_url(query: str, page: int, min_dur: str | None) -> str:
    # xhamster's default order (no order_by) is its best-match ranking.
    url = "https://www.xhamster.com/search?search_text=" + urllib.parse.quote(query)
    return url + (f"&page={page + 1}" if page else "")


def _xh_parse_items(html: str) -> list[dict]:
    """Parse the xhamster listing from the JSON the page embeds:
    "searchResult":{"videoThumbProps":[{"id":..,"duration":..,"title":..,
    "pageURL":..,"views":..}, ...]} (46 items per page)."""
    i = html.find('"videoThumbProps":')
    if i < 0:
        return []
    try:
        videos, _ = json.JSONDecoder().raw_decode(html[html.find("[", i):])
    except json.JSONDecodeError:
        return []
    items = []
    for f in videos:
        if not isinstance(f, dict) or f.get("videoType") != "video":
            continue
        url = f.get("pageURL") or ""
        m = re.search(r"-(xh[0-9A-Za-z]+)$", url)
        dur_s = int(f.get("duration") or 0)
        items.append({
            "id": m.group(1) if m else str(f.get("id", "?")),
            "url": url,
            "title": html_unescape(f.get("title") or ""),
            "duration": fmt_dur(dur_s) if dur_s else "?",
            "duration_s": dur_s,
            "views": int(f.get("views") or 0),
            "thumb": f.get("thumbURL") or f.get("previewThumbURL") or "",
        })
    return items


def _ph_search_url(query: str, page: int, min_dur: str | None) -> str:
    url = "https://www.pornhub.com/video/search?search=" + urllib.parse.quote(query) + "&o=mv"
    return url + (f"&page={page + 1}" if page else "")


def _ph_relevance_url(query: str, page: int, min_dur: str | None) -> str:
    # pornhub's default order (no o=) is relevance.
    url = "https://www.pornhub.com/video/search?search=" + urllib.parse.quote(query)
    return url + (f"&page={page + 1}" if page else "")


def _ph_parse_items(html: str) -> list[dict]:
    """Parse pornhub search cards (<li class="... videoBoxesSearch">):
    data-video-vkey, the thumbnail link's title, the duration var and the
    views var. 31 cards per page."""
    items = []
    starts = [m.start() for m in re.finditer(r'<li class="pcVideoListItem[^"]*videoBoxesSearch"', html)]
    for n, s in enumerate(starts):
        card = html[s:(starts[n + 1] if n + 1 < len(starts) else s + 9000)]
        k = re.search(r'data-video-vkey="((?:ph)?[0-9a-f]+)"', card)
        if not k:
            continue
        t = re.search(r'<a href="/view_video\.php\?viewkey=(?:ph)?[0-9a-f]+" title="([^"]*)"', card)
        d = re.search(r'<var class="[^"]*\bduration\b[^"]*"[^>]*>([\d:]+)</var>', card)
        v = re.search(r'<span class="views">.*?<var>([^<]+)</var>', card, re.S)
        items.append({
            "id": k.group(1),
            "url": "https://www.pornhub.com/view_video.php?viewkey=" + k.group(1),
            "title": html_unescape(t.group(1)) if t else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": parse_view_count(v.group(1)) if v else 0,
            "thumb": extract_thumb(card),
        })
    return items


def _yj_search_url(query: str, page: int, min_dur: str | None) -> str:
    # youjizz's search results are real pages: /search/<query>-<page>.html
    # (1-based, advertised in the page's JSON-LD SearchAction). Spaces are
    # %20-encoded — a literal space breaks urllib for multi-word queries.
    return (f"https://www.youjizz.com/search/"
            f"{urllib.parse.quote(query)}-{page + 1}.html")


def _yj_parse_items(html: str) -> list[dict]:
    """Parse youjizz search cards (<div class="video-thumb" data-videoId="...">):
    the video link for that id, the agego-content-title, the duration in
    <span class="time"> and the raw view count in <span class="format-views">.
    24 items per page."""
    items = []
    for m in re.finditer(r'<div class="video-thumb" data-videoId="(\d+)"', html):
        vid = m.group(1)
        card = html[m.start():m.start() + 3000]
        u = re.search(r'href="(/videos/[^"]*-' + vid + r'\.html)"', card)
        t = re.search(r'class="agego-content-title">([^<]*)<', card)
        d = re.search(r'<span class="time">[^0-9]*([\d:]+)</span>', card)
        v = re.search(r'<span class="format-views">([\d.,]+[kKmM]?)</span>', card)
        items.append({
            "id": vid,
            "url": "https://www.youjizz.com" + (u.group(1) if u else f"/videos/{vid}.html"),
            "title": html_unescape(t.group(1)) if t else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": parse_view_count(v.group(1)) if v else 0,
            "thumb": extract_thumb(card),
        })
    return items


def _tn_search_url(query: str, page: int, min_dur: str | None) -> str:
    # TNAFlix's search box targets /search?what=... (59 per page, &page= is
    # 1-based). Note the ?module=videolist&search=... page looks like a
    # listing but silently ignores its search param.
    url = "https://www.tnaflix.com/search?what=" + urllib.parse.quote(query)
    return url + (f"&page={page + 1}" if page else "")


def _tn_parse_items(html: str) -> list[dict]:
    """Parse TNAFlix result cards (<div data-vid="..." data-num="...">):
    the video link for that id, the video-title, the duration
    (<div class="thumb-icon video-duration">, H:MM:SS or M:SS) and the view
    count (<i class="icon-eye"></i>NN[.N][K]). 59 items per page."""
    items = []
    for m in re.finditer(r'<div data-vid="(\d+)" data-num="\d+"', html):
        vid = m.group(1)
        card = html[m.start():m.start() + 3000]
        u = re.search(r'href="(https://www\.tnaflix\.com/[^"]+/video' + vid + r')"', card)
        t = re.search(r'class="video-title text-break">\s*([^<]+?)\s*</a>', card)
        d = re.search(r'<div class="thumb-icon video-duration">([\d:]+)</div>', card)
        v = re.search(r'<i class="icon-eye"></i>\s*([\d.,]+[kKmM]?)', card)
        # /category/video<id>/video<id> is the canonical URL the site's own
        # player links use, so it works when the card link is missing.
        items.append({
            "id": vid,
            "url": (u.group(1) if u
                    else f"https://www.tnaflix.com/category/video{vid}/video{vid}"),
            "title": html_unescape(t.group(1)) if t else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": parse_view_count(v.group(1)) if v else 0,
            "thumb": extract_thumb(card),
        })
    return items


def _pz_search_url(query: str, page: int, min_dur: str | None) -> str:
    # pornzog's search box now uses /search/?q=... (the old ?query=... param is
    # silently ignored since the 2026 redesign). o=viewed sorts by view count
    # (other valid values: relevance, recent, rated, longest). &page= starts
    # at 1, 25 per page.
    url = "https://pornzog.com/search/?q=" + urllib.parse.quote(query) + "&o=viewed"
    return url + (f"&page={page + 1}" if page else "")


def _pz_relevance_url(query: str, page: int, min_dur: str | None) -> str:
    url = "https://pornzog.com/search/?q=" + urllib.parse.quote(query) + "&o=relevance"
    return url + (f"&page={page + 1}" if page else "")


def _pz_parse_items(html: str) -> list[dict]:
    """Parse pornzog search cards (2026 redesign: <article class="vcard"
    data-vid="...">). The real results live in the sres__grid div, so parsing
    is scoped to it (a "Popular now" banner and other widgets reuse the
    vcard class). Per card:
      - id    : data-vid (numeric; the video page is now /video/<slug>)
      - url   : the thumb link, a slug URL /video/<slug>
      - title : <h3 class="vcard__title">
      - dur   : <span class="vcard__dur"> (e.g. "29:14")
      - views : the bare <span> in <p class="vcard__sub"> ("27 views")
      - thumb : the <img> inside <a class="thumb">
    25 items per page. Falls back to the pre-2026 thumb-video-link layout.
    """
    items = []
    seen = set()
    base = "https://pornzog.com"
    gi = html.find('sres__grid')
    scope = html[gi:] if gi >= 0 else html
    for m in re.finditer(r'<article class="vcard"[^>]*data-vid="(\d+)"', scope):
        vid = m.group(1)
        card = scope[m.start():m.start() + 3500]
        u = re.search(r'<a class="thumb" href="(/video/[^"]+)"', card)
        t = re.search(r'<h3 class="vcard__title"><a[^>]*>([^<]+)</a>', card)
        d = re.search(r'class="vcard__dur"[^>]*>([\d:]+)<', card)
        sub = re.search(r'<p class="vcard__sub">(.*?)</p>', card, re.S)
        views = 0
        if sub:
            v = re.search(r'<span>\s*([\d.,]+[kKmM]?)\s*views?\s*</span>', sub.group(1))
            views = parse_view_count(v.group(1)) if v else 0
        url = (base + u.group(1)) if u else f"{base}/video/{vid}"
        if not t or url in seen:
            continue
        seen.add(url)
        items.append({
            "id": vid,
            "url": url,
            "title": html_unescape(t.group(1)) if t else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": views,
            "thumb": extract_thumb(card),
        })
    if items:
        return items
    # Fallback: pre-2026 layout (<a class="thumb-video-link" href="/video/<id>/...">).
    for m in re.finditer(r'<a class="thumb-video-link[^"]*" href="(/video/(\d+)/[^"]*)"', html):
        url, vid = m.group(1), m.group(2)
        card = html[m.start():m.start() + 3500]
        t = re.search(r'<a class="title"[^>]*>\s*<span>([^<]*)</span>', card)
        d = re.search(r'<div class="duration">([\d:]+)</div>', card)
        if url in seen or not t:
            continue
        seen.add(url)
        items.append({
            "id": vid,
            "url": "https://pornzog.com" + url,
            "title": html_unescape(t.group(1)) if t else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": 0,
            "thumb": extract_thumb(card),
        })
    return items


# ---------------------------------------------------- custom yt-dlp extractor
# pornzog.com has no upstream yt-dlp extractor. Since the 2026 redesign its
# video pages (/video/<slug>) carry the stream directly as progressive MP4
# <source> elements (https://v1.pornzog.com/evideo/mp4/<key>/<height>), so a
# small InfoExtractor reads the page, exposes those MP4s as formats, and keeps
# the site's numeric video id (data-page-vid) for the filename and dedupe.

from yt_dlp.extractor.common import InfoExtractor  # noqa: E402
from yt_dlp.utils import ExtractorError, int_or_none, unescapeHTML  # noqa: E402


class PornZogIE(InfoExtractor):
    # Slug URLs (the old numeric /video/<id> form now 404s); the numeric id
    # for the filename is read back from the page.
    _VALID_URL = r'https?://(?:www\.)?pornzog\.com/video/(?P<id>[^\s/?#]+)'
    IE_NAME = 'pornzog'

    def _real_extract(self, url):
        slug = self._match_id(url)
        webpage = self._download_webpage(url, slug)
        title = self._html_search_regex(
            r'<meta property="og:title" content="([^"]*)"', webpage, 'title', fatal=False)
        if title:
            # og:title is "<Title> - Porn"; drop the site suffix.
            title = re.sub(r'\s*-\s*(PornHog|Porn)\s*$', '', unescapeHTML(title)).strip()
        num_id = (self._html_search_regex(r'data-page-vid="(\d+)"', webpage, 'num_id', fatal=False)
                  or self._html_search_regex(r'data-vid="(\d+)"', webpage, 'num_id2', fatal=False))
        duration = int_or_none(self._html_search_regex(
            r'<meta property="og:video:duration" content="(\d+)"', webpage, 'duration',
            default=None))
        formats = []
        for m in re.finditer(
                r'<source src="(https://[^"]+/evideo/mp4/[^/]+/(\d+))" type="video/mp4"', webpage):
            formats.append({
                'url': m.group(1),
                'ext': 'mp4',
                'height': int(m.group(2)),
                'format_id': f'mp4-{m.group(2)}p',
                'vcodec': 'h264',
                'acodec': 'aac',
            })
        if not formats:
            raise ExtractorError('could not find any MP4 source on the page')
        self._sort_formats(formats)
        return {
            'id': num_id or slug,
            'title': title or slug,
            'duration': duration,
            'formats': formats,
            'webpage_url': url,
        }


def _register_custom_ie(y, ie_cls):
    """Register a custom extractor on a YoutubeDL instance.

    yt-dlp picks the FIRST extractor in _ies whose suitable() matches, and
    the Generic extractor (which matches every URL) must therefore come
    after site-specific ones — add_info_extractor() appends to the end, so
    move the entry in front of Generic afterwards."""
    ie = ie_cls()
    y.add_info_extractor(ie)
    key = ie.ie_key()
    items = [(k, v) for k, v in y._ies.items() if k != key]
    out, placed = [], False
    for k, v in items:
        if k.lower() == "generic" and not placed:
            out.append((key, y._ies[key]))
            placed = True
        out.append((k, v))
    if not placed:
        out.append((key, y._ies[key]))
    y._ies = dict(out)


# xmateur has no upstream yt-dlp extractor either. Its /video/<id>/<slug>/
# pages carry the stream as a progressive MP4 (a get_file URL) in the
# player's flashvars (video_url) and in the "Download" tab, so a small
# InfoExtractor reads those out and exposes the MP4 as a single format.
class XmateurIE(InfoExtractor):
    _VALID_URL = r'https?://(?:www\.)?xmateur\.com/video/(?P<id>\d+)/[^\s/?#]+/?'
    IE_NAME = 'xmateur'

    def _real_extract(self, url):
        vid = self._match_id(url)
        webpage = self._download_webpage(url, vid)
        title = self._html_search_regex(
            r'<meta property="og:title" content="([^"]*)"', webpage, 'title',
            fatal=False)
        if title:
            title = unescapeHTML(title).strip()
        duration = int_or_none(self._html_search_regex(
            r'<meta property="video:duration" content="(\d+)"', webpage,
            'duration', default=None))
        thumbnail = self._html_search_regex(
            r'<meta property="og:image" content="([^"]*)"', webpage,
            'thumbnail', fatal=False)
        vurl = self._html_search_regex(
            r"video_url:\s*'(https?://[^']+)'", webpage, 'video_url', fatal=False)
        if not vurl:
            vurl = self._html_search_regex(
                r"(https?://[^'\"]*get_file/\d+/[a-f0-9]+/\d*/" + vid + "/"
                + vid + r"\.mp4/\?[^'\"]+)", webpage, 'video_url2', fatal=False)
        if not vurl:
            raise ExtractorError('could not find the video MP4 url on the page')
        formats = [{
            'url': vurl,
            'ext': 'mp4',
            'vcodec': 'h264',
            'acodec': 'aac',
            'http_headers': {'Referer': url},
        }]
        self._sort_formats(formats)
        return {
            'id': vid,
            'title': title or vid,
            'duration': duration,
            'thumbnail': thumbnail,
            'formats': formats,
            'webpage_url': url,
        }


# -------------------------------------------------------------- youtube search
# YouTube has no stable public results HTML, so search results are read out
# of the `var ytInitialData = {...}` JSON blob embedded in the search page
# (the same blob the site's own JS renders). Downloading a watch?v= URL uses
# yt-dlp's built-in YouTube extractor (see download_one), so only the search
# side needs a backend here.

def _yt_search_url(query: str, page: int, min_dur: str | None) -> str:
    # The search page embeds its first batch of results in `ytInitialData`;
    # &page= is 1-based. &hl=en keeps the result text in a stable format.
    url = ("https://www.youtube.com/results?search_query="
           + urllib.parse.quote(query) + "&hl=en")
    return url + (f"&page={page + 1}" if page else "")


def _yt_relevance_url(query: str, page: int, min_dur: str | None) -> str:
    # YouTube already orders results by relevance, so the "best match" base
    # pool uses the same URL; the local match ranking is applied on top.
    return _yt_search_url(query, page, min_dur)


def _yt_extract_json(html: str) -> dict | None:
    """Return the page's embedded `ytInitialData` object, or None.

    A string/escape-aware balanced-brace scan is used instead of a regex so a
    stray `};` inside the JSON cannot truncate it.
    """
    i = html.find("ytInitialData")
    if i < 0:
        return None
    b = html.find("{", i)
    if b < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for j in range(b, len(html)):
        c = html[j]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[b:j + 1])
                except ValueError:
                    return None
    return None


def _yt_parse_items(html: str) -> list[dict]:
    """Parse YouTube search results out of the embedded `ytInitialData`.

    Every result is a `videoRenderer` object; they are collected wherever
    nested (YouTube reshuffles its layout often) and the videoId, title,
    duration, view count and thumbnail are read out of each.
    """
    data = _yt_extract_json(html)
    if not data:
        return []
    items: list[dict] = []
    seen: set[str] = set()

    def add(vr: dict) -> None:
        vid = vr.get("videoId")
        if not vid or vid in seen:
            return
        seen.add(vid)
        t = vr.get("title") or {}
        title = t.get("simpleText") or "".join(
            r.get("text", "") for r in (t.get("runs") or []))
        dur = (vr.get("lengthText") or {}).get("simpleText") or ""
        views = (vr.get("viewCountText") or {}).get("simpleText") or ""
        mv = re.match(r"([\d.,]+[kKmM]?)", views)
        thumbs = (vr.get("thumbnail") or {}).get("thumbnails") or []
        items.append({
            "id": vid,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "title": html_unescape(title),
            "duration": dur or "?",
            "duration_s": duration_seconds(dur) if dur else 0,
            "views": parse_view_count(mv.group(1)) if mv else 0,
            "thumb": thumbs[-1].get("url", "") if thumbs else "",
        })

    def walk(node) -> None:
        if isinstance(node, dict):
            vr = node.get("videoRenderer")
            if isinstance(vr, dict):
                add(vr)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return items


def _rt_search_url(query: str, page: int, min_dur: str | None) -> str:
    url = "https://www.redtube.com/?fsearch=" + urllib.parse.quote(query)
    return url + (f"&page={page + 1}" if page else "")


def _rt_parse_items(html: str) -> list[dict]:
    """Parse redtube search cards (<li ... data-video-id="...">, ~72/page):
    the /<id> link, the thumbnail img alt (title), the duration badge and the
    first info-views span (view count) in each card."""
    items = []
    starts = [(m.start(), m.group(1)) for m in
              re.finditer(r'<li[^>]*data-video-id="(\d+)"', html)]
    for n, (s, vid) in enumerate(starts):
        card = html[s:(starts[n + 1][0] if n + 1 < len(starts) else s + 3500)]
        t = re.search(r'alt="([^"]+)"', card)
        d = re.search(r'tm_video_duration">([\d:]+)<', card)
        v = re.search(r"info-views'>([\d.,]+[kKmM]?)<", card)
        th = re.search(r'data-o_thumb="([^"]+)"', card)
        items.append({
            "id": vid,
            "url": "https://www.redtube.com/" + vid,
            "title": html_unescape(t.group(1)) if t else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": parse_view_count(v.group(1)) if v else 0,
            "thumb": th.group(1) if th else "",
        })
    return items


def _yp_search_url(query: str, page: int, min_dur: str | None) -> str:
    url = "https://www.youporn.com/search/?s=" + urllib.parse.quote(query)
    return url + (f"&p={page + 1}" if page else "")


def _yp_parse_items(html: str) -> list[dict]:
    """Parse youporn search cards (<article data-video-id="...">, ~40/page):
    the /watch/<id>/ link, the article aria-label (title), the duration badge
    and the 'Views:' info-views span in each card."""
    items = []
    starts = [m.start() for m in
              re.finditer(r'<article[^>]*data-video-id="\d+"', html)]
    for n, s in enumerate(starts):
        card = html[s:(starts[n + 1] if n + 1 < len(starts) else s + 3500)]
        w = re.search(r'href="(/watch/(\d+)/[^"]*)"', card)
        if not w:
            continue
        a = re.search(r'aria-label="([^"]+)"', card)
        d = re.search(r'tm_video_duration">\s*<span>\s*([\d:]+)', card)
        v = re.search(r'Views: </span>([\d.,]+[kKmM]?)', card)
        th = re.search(r'data-poster="([^"]+)"', card)
        items.append({
            "id": w.group(2),
            "url": "https://www.youporn.com" + w.group(1),
            "title": html_unescape(a.group(1)) if a else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": parse_view_count(v.group(1)) if v else 0,
            "thumb": th.group(1) if th else "",
        })
    return items


def _ep_search_url(query: str, page: int, min_dur: str | None) -> str:
    # eporner's "videos" tag filtered to the query, sorted by most-viewed
    url = ("https://www.eporner.com/tag/videos/most-viewed/?include="
           + urllib.parse.quote(query))
    return url + (f"&page={page + 1}" if page else "")


def _ep_relevance_url(query: str, page: int, min_dur: str | None) -> str:
    # eporner's real search box (best-match order)
    url = ("https://www.eporner.com/search/videos/?search="
           + urllib.parse.quote(query))
    return url + (f"&page={page + 1}" if page else "")


def _ep_parse_items(html: str) -> list[dict]:
    """Parse eporner result cards (<div class="mb" data-id="...">, ~50/page):
    the /video-<code>/ link, the thumbnail img alt (title — may carry
    zero-width spaces), the mbtim duration span and the mbvie views span."""
    items = []
    starts = [(m.start(), m.group(1)) for m in
              re.finditer(r'<div class="mb[^"]*" data-id="(\d+)"', html)]
    for n, (s, vid) in enumerate(starts):
        card = html[s:(starts[n + 1][0] if n + 1 < len(starts) else s + 2000)]
        u = re.search(r'href="(/video-[^\s"]+)"', card)
        t = re.search(r'alt="([^"]+)"', card)
        d = re.search(r'mbtim"[^>]*>([\d:]+)<', card)
        v = re.search(r'mbvie"[^>]*>([\d.,]+)<', card)
        th = re.search(r'src="(https://[^"]*eporner[^"]*\.jpg[^"]*)"', card)
        items.append({
            "id": vid,
            "url": "https://www.eporner.com" + (u.group(1) if u else ""),
            "title": html_unescape(t.group(1)).replace("\u200b", "").strip() if t else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": parse_view_count(v.group(1)) if v else 0,
            "thumb": th.group(1) if th else "",
        })
    return items


def _dt_search_url(query: str, page: int, min_dur: str | None) -> str:
    # drtuber's search pages are path-paginated: /search/videos/<query>/<n>
    url = "https://www.drtuber.com/search/videos/" + urllib.parse.quote(query)
    return url + (f"/{page + 1}" if page else "")


def _dt_parse_items(html: str) -> list[dict]:
    """Parse drtuber result cards (<a href="/video/<id>/..." class="th
    ch-video">, ~66/page): the thumbnail img alt (title) and the time_thumb
    duration. The cards show a like-ratio, not a view count, so views is 0."""
    items = []
    for m in re.finditer(r'<a href="(/video/(\d+)/[^"]*)" class="th ch-video', html):
        card = html[m.start():m.start() + 900]
        t = re.search(r'alt="([^"]+)"', card)
        d = re.search(r'time_thumb.*?<em>([\d:]+)</em>', card, re.S)
        th = re.search(r'src="(https://[^"]*\.jpg[^"]*)"', card)
        items.append({
            "id": m.group(2),
            "url": "https://www.drtuber.com" + m.group(1),
            "title": html_unescape(t.group(1)) if t else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": 0,
            "thumb": th.group(1) if th else "",
        })
    return items


def _sb_search_url(query: str, page: int, min_dur: str | None) -> str:
    url = "https://www.spankbang.com/videos?search=" + urllib.parse.quote(query)
    return url + (f"&page={page + 1}" if page else "")


def _sb_parse_items(html: str) -> list[dict]:
    """Parse spankbang result links (href="/videos/<id>/..."). Spankbang sits
    behind a Cloudflare challenge, so this only runs when the page loads."""
    items = []
    for m in re.finditer(r'href="(/videos/([a-z0-9]{5,})/[^"]*)"', html, re.I):
        card = html[m.start():m.start() + 700]
        t = re.search(r'title="([^"]+)"', card)
        d = re.search(r'>(\d{1,2}:\d{2}(?::\d{2})?)<', card)
        th = re.search(r'(?:src|data-src)="(https://[^"]+\.(?:jpg|jpeg|png|webp)[^"]*)"', card)
        items.append({
            "id": m.group(2),
            "url": "https://www.spankbang.com" + m.group(1),
            "title": html_unescape(t.group(1)) if t else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": 0,
            "thumb": th.group(1) if th else "",
        })
    return items


def _xm_search_url(query: str, page: int, min_dur: str | None) -> str:
    # xmateur search is /search/<query>/ (the page's own form targets
    # /search/%QUERY%/); multi-word queries keep their spaces (URL-encoded
    # %20). The server renders 40 results per plain GET; deeper pages load
    # client-side via AJAX (data-action="ajax") and the page is ignored on a
    # direct GET, so the pool caps at the first 40. `page` is accepted for
    # interface parity but always serves that single page.
    url = "https://xmateur.com/search/" + urllib.parse.quote(query.strip())
    return url + "/"


def _xm_parse_items(html: str) -> list[dict]:
    """Parse xmateur search cards (<div class="item">, 40/page): the
    /video/<id>/<slug>/ link + title, the thumbnail img data-original, the
    <div class="duration"> and the <div class="views"> (e.g. "23K")."""
    items = []
    starts = [m.start() for m in re.finditer(r'<div class="item', html)]
    for n, s in enumerate(starts):
        card = html[s:(starts[n + 1] if n + 1 < len(starts) else s + 2500)]
        u = re.search(r'href="(https://xmateur\.com/video/(\d+)/[^"]+)"', card)
        if not u:
            continue
        t = re.search(r'class="title"[^>]*>\s*([^<]+?)\s*<', card)
        d = re.search(r'class="duration">\s*([\d:]+)', card)
        v = re.search(r'class="views">\s*([\d.,]+[kKmM]?)', card)
        th = re.search(r'data-original="(https://[^"]+)"', card)
        items.append({
            "id": u.group(2),
            "url": u.group(1),
            "title": html_unescape(t.group(1)) if t else "",
            "duration": d.group(1) if d else "?",
            "duration_s": duration_seconds(d.group(1)) if d else 0,
            "views": parse_view_count(v.group(1)) if v else 0,
            "thumb": th.group(1) if th else "",
        })
    return items


SITES = {
    "xvideos": {"domains": ("xvideos.com",), "page_size": 24,
                "search_url": _xv_search_url, "relevance_url": _xv_relevance_url,
                "parse_items": _xv_parse_items},
    "xhamster": {"domains": ("xhamster.com", "xhms.pro", "xhday.com", "xhvid.com"),
                 "page_size": 46,
                 "search_url": _xh_search_url, "relevance_url": _xh_relevance_url,
                 "parse_items": _xh_parse_items},
    "pornhub": {"domains": ("pornhub.com",), "page_size": 31,
                "search_url": _ph_search_url, "relevance_url": _ph_relevance_url,
                "parse_items": _ph_parse_items},
    "youjizz": {"domains": ("youjizz.com",), "page_size": 24,
                "search_url": _yj_search_url, "relevance_url": _yj_search_url,
                "parse_items": _yj_parse_items},
    "tnaflix": {"domains": ("tnaflix.com",), "page_size": 59,
                "search_url": _tn_search_url, "relevance_url": _tn_search_url,
                "parse_items": _tn_parse_items},
    "pornzog": {"domains": ("pornzog.com",), "page_size": 25,
                "search_url": _pz_search_url, "relevance_url": _pz_relevance_url,
                "parse_items": _pz_parse_items},
    "youtube": {"domains": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
                "page_size": 20,
                "search_url": _yt_search_url, "relevance_url": _yt_relevance_url,
                "parse_items": _yt_parse_items},
    "redtube": {"domains": ("redtube.com",), "page_size": 40,
                "search_url": _rt_search_url, "relevance_url": _rt_search_url,
                "parse_items": _rt_parse_items},
    "youporn": {"domains": ("youporn.com",), "page_size": 40,
                "search_url": _yp_search_url, "relevance_url": _yp_search_url,
                "parse_items": _yp_parse_items},
    "eporner": {"domains": ("eporner.com",), "page_size": 40,
                "search_url": _ep_search_url, "relevance_url": _ep_relevance_url,
                "parse_items": _ep_parse_items},
    "drtuber": {"domains": ("drtuber.com", "drtuber.club"), "page_size": 40,
                "search_url": _dt_search_url, "relevance_url": _dt_search_url,
                "parse_items": _dt_parse_items},
    "spankbang": {"domains": ("spankbang.com",), "page_size": 30,
                  "search_url": _sb_search_url, "relevance_url": _sb_search_url,
                  "parse_items": _sb_parse_items},
    "xmateur": {"domains": ("xmateur.com",), "page_size": 40,
                "search_url": _xm_search_url, "parse_items": _xm_parse_items},
}


# The "all sites" cross-site search stays limited to the dedicated sites;
# YouTube is searchable/downloadable on its own but is not mixed into "all".
ALL_SITES = tuple(name for name in SITES if name != "youtube")


def site_from_url(url: str) -> str | None:
    host = urllib.parse.urlparse(url).netloc.lower()
    for name, cfg in SITES.items():
        if any(host == d or host.endswith("." + d) for d in cfg["domains"]):
            return name
    return None


def query_tokens(query: str) -> list[str]:
    """Lower-case alphanumeric tokens (>=2 chars) of a search query.

    Used for the local "best match" relevance scoring. Falls back to all
    tokens when every token is a single character.
    """
    toks = re.findall(r"[a-z0-9]+", (query or "").lower())
    kept = [t for t in toks if len(t) >= 2]
    return kept if kept else toks


def relevance_score(tokens: list[str], title: str) -> float:
    """How well `title` matches the query `tokens` (0..~2, higher = better).

    The base score is the fraction of query tokens present in the title
    (substring match, so "japan" also matches "japanese"); a full-phrase
    match adds a bonus. The score is site-agnostic, so results from
    different sites are directly comparable.
    """
    t = (title or "").lower()
    if not tokens or not t:
        return 0.0
    matched = sum(1 for tok in tokens if tok in t)
    score = matched / len(tokens)
    if len(tokens) > 1 and " ".join(tokens) in t:
        score += 1.0
    return score


def rank_results(pool: list[dict], query: str, sort: str = "views") -> list[dict]:
    """Return `pool` sorted for display.

    sort='views' ranks by view count (descending). sort='match' ranks by
    relevance_score against the query (descending, ties broken by views).
    The input list is not mutated.
    """
    items = list(pool)
    if sort == "match":
        tokens = query_tokens(query)
        for it in items:
            it["_match"] = relevance_score(tokens, it["title"])
        items.sort(key=lambda r: (-r["_match"], -r["views"]))
    else:
        items.sort(key=lambda r: r["views"], reverse=True)
    return items


# Common short function words ignored by the strict search filter: a result
# only has to contain the "content" words of the query, not the little words.
STOP_WORDS = frozenset({
    "a", "an", "the", "and", "or", "nor", "but", "to", "of", "in", "on", "at",
    "by", "for", "with", "from", "up", "down", "out", "about", "into", "over",
    "under", "vs", "v", "is", "are", "was", "were", "be", "being", "it", "its",
    "this", "that", "these", "those", "my", "your", "his", "her", "our",
    "their", "so", "no", "not", "do", "does", "did", "will", "would", "can",
    "could", "should", "if", "then", "than",
})


def title_has_all_words(query: str, title: str) -> bool:
    """True when every *content* word of `query` appears in `title`
    (case-insensitive substring, so "japan" also matches "japanese"). The
    title may have extra words — it just has to include all the search words;
    short function words (a, the, to, in, ...) are ignored. Powers the "strict
    search" filter."""
    tokens = [tok for tok in query_tokens(query) if tok not in STOP_WORDS]
    if not tokens:
        return True  # nothing meaningful to require
    t = (title or "").lower()
    return all(tok in t for tok in tokens)


def filter_strict(pool: list[dict], query: str) -> list[dict]:
    """Strict search: keep only results whose title contains every content
    word of the query (short words like a/the/to/in are ignored; the title may
    have extra words). The sites' own search is fuzzy and can surface loosely
    related videos; this drops any result missing one of the search words."""
    return [r for r in pool if title_has_all_words(query, r["title"])]


def fetch_search_pool(query: str, pool: int, min_dur: str | None,
                      site: str, relevance: bool = False) -> list[dict]:
    """Collect search results on `site` up to `pool` items.

    By default the site's most-viewed ordering is fetched; with
    `relevance=True` the site's own best-match ordering is used instead
    (each site's `relevance_url`). min_dur is a --min-duration label (e.g.
    '10min'); only xvideos applies it server-side, on the other sites the
    floor is enforced client-side by the caller.
    """
    cfg = SITES[site]
    per_page = cfg["page_size"]
    urlfn = cfg["relevance_url"] if relevance else cfg["search_url"]
    found: dict[str, dict] = {}
    for p in range((pool + per_page - 1) // per_page + 1):
        if p:
            time.sleep(2.0)  # be polite between pages (site 404s on <2s bursts)
        url = urlfn(query, p, min_dur)
        try:
            page_items = cfg["parse_items"](http_get(url))
        except Exception as e:
            print(f"    search page {p + 1}: fetch failed ({type(e).__name__}: {e})")
            break
        if not page_items:
            break
        new = 0
        for it in page_items:
            if it["id"] not in found:
                found[it["id"]] = it
                new += 1
        print(f"    search page {p + 1}: +{new} new (pool {len(found)})")
        if len(found) >= pool or new == 0:
            break
    return list(found.values())


def fetch_all_pools(query: str, pool: int, min_dur: str | None,
                    relevance: bool = False) -> list[dict]:
    """Fetch search pools from every site IN PARALLEL, tag each result with
    its `site`, and return the merged list (deduped by URL).

    One worker per site, each paced independently, so the total time is
    about one site's worth of paging, not the sum. With relevance=False the
    sites' most-viewed orderings are fetched (so the caller can rank the
    merged pool by view count across sites); with relevance=True each site's
    own best-match ordering is fetched (so the caller can rank by relevance
    — and a site whose videos best match the query will dominate the top).
    A site that fails just contributes no results; the search still succeeds
    with the rest.
    """
    from concurrent.futures import ThreadPoolExecutor

    def one(site: str) -> list[dict]:
        try:
            items = fetch_search_pool(query, pool, min_dur, site, relevance=relevance)
        except Exception as e:
            print(f"    [{site}] search failed: {type(e).__name__}: {e}")
            return []
        for it in items:
            it["site"] = site
        return items

    merged: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=len(ALL_SITES)) as ex:
        for items in ex.map(one, ALL_SITES):
            for it in items:
                if it["url"] not in merged:
                    merged[it["url"]] = it
    return list(merged.values())


def search_and_download(query: str, count: int, pool: int, min_dur: str | None,
                        site: str, out_dir: Path, ffbin: Path, keep_orig: bool,
                        sort: str = "views", strict: bool = False) -> list[tuple[str, bool]]:
    """Search, rank (by view count or by best match), download the top N that
    are not already downloaded."""
    threshold = min_duration_seconds(min_dur) if min_dur else 0
    relevance = (sort == "match")
    rank_word = "best match" if relevance else "view count"
    desc = f"search [{site}]: {query!r}"
    if min_dur:
        where = " via site filter" if site == "xvideos" else ""
        desc += f" (min {min_dur}, enforced{where} and client-side)"
    desc += f" — fetching up to {pool} results, then taking the top {count} by {rank_word}"
    print("\n" + desc)
    if site == "all":
        pool_items = fetch_all_pools(query, pool, min_dur, relevance=relevance)
    else:
        pool_items = fetch_search_pool(query, pool, min_dur, site, relevance=relevance)
    if not pool_items:
        print("    no results found")
        return []
    if threshold:
        before = len(pool_items)
        pool_items = [r for r in pool_items
                      if (r["duration_s"] or duration_seconds(r["duration"])) >= threshold]
        if len(pool_items) < before:
            print(f"    filtered out {before - len(pool_items)} results under {min_dur} (client-side check)")
        if not pool_items:
            print("    no results left after the duration filter")
            return []
    if strict:
        before = len(pool_items)
        pool_items = filter_strict(pool_items, query)
        print(f"    strict search: kept {len(pool_items)} of {before} results whose title "
              f"contains every word in {query!r}")
        if not pool_items:
            print("    no results left after strict filtering")
            return []
    pool_items = rank_results(pool_items, query, sort)
    top = pool_items[:count]
    print(f"\nTop {len(top)} of {len(pool_items)} by {rank_word}:")
    for i, r in enumerate(top, 1):
        print(f"  {i:>2}. {r['views']:>10,} views  {r['duration']:>8}  {r['title'][:58]}  [{r['id']}]")

    # Walk the full ranked list and stop once `count` successes are in: a
    # dead or removed video (404/410) is replaced by the next-highest result
    # instead of eating its slot.
    results = []
    got = 0
    for r in pool_items:
        if got >= count:
            break
        if already_downloaded(out_dir, r["id"]):
            print(f"\n=== SKIP (already downloaded): {r['title']} [{r['id']}]")
            results.append((r["url"], True))
            got += 1
            continue
        try:
            ok = bool(download_one(r["url"], out_dir, ffbin, keep_orig))
        except Exception as e:
            print(f"\n    FAIL: {type(e).__name__}: {e}")
            ok = False
        if ok:
            got += 1
        else:
            print("    replacing with the next-highest result...")
            time.sleep(10)  # failures can be rate-limits (e.g. PH 410s); back off
        results.append((r["url"], ok))
        if got < count:
            time.sleep(2)  # keep the request rate polite between downloads
    return results


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(
        description="Download videos as verified MP4s from xvideos / xhamster / "
                    "pornhub / youjizz / tnaflix / pornzog / redtube / youporn / "
                    "eporner / drtuber / spankbang / youtube.")
    ap.add_argument("urls", nargs="*", help="video page URL(s)")
    ap.add_argument("--search", metavar="QUERY",
                    help="search mode: download the top --count results for "
                         "QUERY (see --site / --sort / --pool)")
    ap.add_argument("--site", choices=tuple(SITES) + ("all",), default="xvideos",
                    help="search mode: which site to search, or 'all' to search "
                         "every site and rank across them (default: xvideos)")
    ap.add_argument("--count", type=int, default=5,
                    help="search mode: how many videos to download (default 5)")
    ap.add_argument("--pool", type=int, default=120,
                    help="search mode: how many results to fetch before ranking by views (default 120)")
    ap.add_argument("--min-duration", choices=DURF_VALUES, default=None,
                    help="search mode: only download videos at least this long "
                         "(xvideos: site durf filter; other sites: client-side check; default: no limit)")
    ap.add_argument("--sort", choices=("views", "match"), default="views",
                    help="search mode: rank by view count (default) or by best match to the query")
    ap.add_argument("--strict", action="store_true",
                    help="search mode: only download results whose title contains "
                         "every content word of the query (short words like "
                         "'to'/'in' are ignored; the title may have extra words) "
                         "(default: off)")
    ap.add_argument("--out", default=str(DEFAULT_OUT),
                    help=f"output folder (default: {DEFAULT_OUT})")
    ap.add_argument("--ffmpeg", default=None,
                    help="bin dir containing ffmpeg.exe + ffprobe.exe")
    ap.add_argument("--keep-orig", action="store_true",
                    help="keep the original file if conversion was needed")
    args = ap.parse_args()

    if not args.urls and not args.search:
        ap.error('give one or more video URLs, or --search "query"')

    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ffbin = find_bin_dir(args.ffmpeg)
    print(f"output: {out_dir}")
    print(f"ffmpeg: {(ffbin / 'ffmpeg.exe')}")

    if args.search:
        results = search_and_download(args.search, args.count, args.pool, args.min_duration,
                                      args.site, out_dir, ffbin, args.keep_orig,
                                      sort=args.sort, strict=args.strict)
    else:
        results = []
        for i, url in enumerate(args.urls):
            try:
                results.append((url, bool(download_one(url, out_dir, ffbin, args.keep_orig))))
            except Exception as e:  # keep going to the next URL
                print(f"\n    FAIL: {type(e).__name__}: {e}")
                results.append((url, False))
            if i + 1 < len(args.urls):
                time.sleep(2)

    print("\n" + "=" * 64)
    for url, ok in results:
        print(f"{'OK   ' if ok else 'FAIL '} {url}")
    sys.exit(0 if all(ok for _, ok in results) else 1)


if __name__ == "__main__":
    main()

