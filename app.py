"""vdownload — pdownload reimagined as a Vercel web app.

A thin Flask server: it serves the front-end and a small JSON API. The site
search and stream resolution reuse download.py; media is proxied through the
server so the browser always sends the video's own Referer. The *browser* then
writes each downloaded file into a local folder the user picked (File System
Access API) — so downloads land on the user's own computer, not on a server.

Deploy: Vercel auto-detects Flask (requirements.txt) and runs this app as
Vercel Functions. Set the VD_PASS environment variable to a shared access code.
Leave it empty to run open (anyone with the URL).
"""
import os
import re
import hmac
import hashlib
import tempfile
import shutil
import urllib.parse
import urllib.request
import urllib.error

from flask import (Flask, request, jsonify, send_from_directory,
                   Response, make_response)

import download as dl
from streamlib import resolve_stream, download_video
import store

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
SEARCH_POOL = 120          # results fetched per site before ranking (same as CLI)
SEARCH_SHOWN = 25          # the UI shows the top N by view count
TOKEN_SALT = b"vdownload-token-v1"

app = Flask(__name__, static_folder=None)
application = app          # WSGI entrypoint alias

# ---------------------------------------------------------------- access codes
# Two optional access codes. Signing in with VD_PASS gives a normal "user"
# session (search + download); signing in with ADMIN_PW gives an "admin"
# session (everything a user can do, plus the Saved-downloads manager). Either
# can be left empty; if both are empty the site is open to anyone as a user.
PASS = os.environ.get("VD_PASS", "").strip()
ADMIN_PW = os.environ.get("ADMIN_PW", "").strip()


def _htok(pw: str) -> str:
    return hmac.new(pw.encode("utf-8"), TOKEN_SALT, hashlib.sha256).hexdigest()


def _provided_token() -> str:
    h = request.headers.get("Authorization", "")
    if h.startswith("Bearer "):
        return h[7:].strip()
    return request.cookies.get("vd_token") or ""


def _role_for_token(tok: str):
    """'admin' / 'user' / None for a given token (constant-time compares)."""
    if not tok:
        return None
    if ADMIN_PW and hmac.compare_digest(tok, _htok(ADMIN_PW)):
        return "admin"
    if PASS and hmac.compare_digest(tok, _htok(PASS)):
        return "user"
    return None


def _current_role():
    if not PASS and not ADMIN_PW:
        return "user"  # open mode
    return _role_for_token(_provided_token())


@app.before_request
def _gate():
    p = request.path
    # public: the front-end assets and the login endpoint
    if p in ("/", "/app.js", "/styles.css", "/hls.min.js") or p.startswith(("/favicon", "/api/login")):
        return None
    if p.startswith("/api/"):
        role = _current_role()
        if role is None:
            return jsonify(ok=False, error="not logged in"), 401
        if p.startswith("/api/admin/") and role != "admin":
            return jsonify(ok=False, error="admin access only"), 403
    return None


# ------------------------------------------------------------------- front-end
@app.route("/")
def index():
    return send_from_directory(WEB_DIR, "index.html")


@app.route("/app.js")
def app_js():
    return send_from_directory(WEB_DIR, "app.js", mimetype="text/javascript")


@app.route("/styles.css")
def styles():
    return send_from_directory(WEB_DIR, "styles.css", mimetype="text/css")


@app.route("/hls.min.js")
def hls_js():
    return send_from_directory(WEB_DIR, "hls.min.js", mimetype="text/javascript")


# ------------------------------------------------------------------------ auth
@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    pw = (data.get("pass") or "").strip()
    if ADMIN_PW and hmac.compare_digest(pw, ADMIN_PW):
        role, tok = "admin", _htok(ADMIN_PW)
    elif PASS and hmac.compare_digest(pw, PASS):
        role, tok = "user", _htok(PASS)
    elif not PASS and not ADMIN_PW:
        role, tok = "user", "open"
    else:
        return jsonify(ok=False, error="wrong access code"), 401
    resp = make_response(jsonify(ok=True, token=tok, role=role))
    resp.set_cookie("vd_token", tok, httponly=True, samesite="Lax",
                    max_age=60 * 60 * 24 * 30, secure=request.is_secure)
    return resp


@app.route("/api/logout", methods=["POST"])
def logout():
    resp = make_response(jsonify(ok=True))
    resp.delete_cookie("vd_token")
    return resp


# ---------------------------------------------------------------------- config
@app.route("/api/config")
def config():
    return jsonify(ok=True,
                   sites=list(dl.SITES),
                   min_durations=list(dl.DURF_VALUES),
                   search_shown=SEARCH_SHOWN,
                   search_shown_options=[25, 50, 75, 100],
                   search_sorts=["views", "match"],
                   login_required=bool(PASS),
                   role=_current_role(),
                   storage=store.enabled())


# ---------------------------------------------------------------------- search
@app.route("/api/search", methods=["POST"])
def search():
    req = request.get_json(silent=True) or {}
    site = (req.get("site") or "xvideos").strip()
    query = (req.get("query") or "").strip()
    all_sites = (site == "all")
    if not all_sites and site not in dl.SITES:
        return jsonify(ok=False, error=f"unknown site: {site}"), 400
    if not query:
        return jsonify(ok=False, error="empty query"), 400
    sort = (req.get("sort") or "views").strip()
    if sort not in ("views", "match"):
        return jsonify(ok=False, error=f"bad sort: {sort}"), 400
    try:
        shown = int(req.get("shown") or SEARCH_SHOWN)
    except (TypeError, ValueError):
        shown = SEARCH_SHOWN
    shown = max(1, min(shown, 100))
    min_dur = req.get("min_duration") or None
    if min_dur and min_dur not in dl.DURF_VALUES:
        return jsonify(ok=False, error=f"bad min_duration: {min_dur}"), 400
    relevance = (sort == "match")
    strict = bool(req.get("strict"))
    try:
        if all_sites:
            pool = dl.fetch_all_pools(query, SEARCH_POOL, min_dur, relevance=relevance)
        else:
            pool = dl.fetch_search_pool(query, SEARCH_POOL, min_dur, site,
                                        relevance=relevance)
    except Exception as e:
        return jsonify(ok=False, error=f"search failed: {type(e).__name__}: {e}"), 500
    # same client-side duration floor the CLI applies (before ranking)
    threshold = dl.min_duration_seconds(min_dur) if min_dur else 0
    if threshold:
        pool = [r for r in pool
                if (r.get("duration_s") or dl.duration_seconds(r.get("duration", "")))
                >= threshold]
    if strict:
        pool = dl.filter_strict(pool, query)
    pool = dl.rank_results(pool, query, sort)
    top = pool[:shown]
    return jsonify(ok=True, items=top, pool_size=len(pool),
                   site="all" if all_sites else site, query=query,
                   sort=sort, shown=shown, strict=strict)


# ---------------------------------------------------------------------- stream
@app.route("/api/stream", methods=["POST"])
def stream():
    req = request.get_json(silent=True) or {}
    url = (req.get("url") or "").strip()
    ref = (req.get("ref") or "").strip() or url
    if not url.startswith(("http://", "https://")):
        return jsonify(ok=False, error="bad url"), 400
    res = resolve_stream(url, ref)
    res["ok"] = "error" not in res
    return jsonify(res)


# ----------------------------------------------------------------- media proxy
def _proxy_headers(referer: str) -> dict:
    headers = {"User-Agent": dl.UA, "Accept": "*/*",
               "Accept-Language": "en-US,en;q=0.9"}
    if referer:
        rp = urllib.parse.urlparse(referer)
        headers["Referer"] = referer
        headers["Origin"] = f"{rp.scheme}://{rp.netloc}"
    return headers


def _open_upstream(url: str, referer: str, timeout: int, extra: dict = None):
    headers = _proxy_headers(referer)
    if extra:
        headers.update(extra)
    reqobj = urllib.request.Request(url, headers=headers, method="GET")
    return urllib.request.urlopen(reqobj, timeout=timeout)


def _proxy(url: str, referer: str, timeout: int, cap: int = 0):
    """Fetch `url` from the CDN and forward the bytes, honouring Range for
    seeking (used by <video>). `cap` optionally limits bytes read (thumbnails)."""
    extra = {}
    rng = request.headers.get("Range")
    if rng:
        extra["Range"] = rng
    try:
        up = _open_upstream(url, referer, timeout, extra)
    except urllib.error.HTTPError as e:
        code = e.code if 400 <= e.code < 500 else 502
        return jsonify(ok=False, error=f"upstream returned {e.code}"), code
    except Exception as e:
        return jsonify(ok=False, error=f"upstream fetch failed: {type(e).__name__}"), 502
    with up:
        data = up.read() if not cap else up.read(cap)
        ctype = up.headers.get("Content-Type") or "application/octet-stream"
        status = up.status
        content_range = up.headers.get("Content-Range")
    resp = Response(data, status=status, mimetype=ctype)
    resp.headers["Accept-Ranges"] = "bytes"
    if content_range:
        resp.headers["Content-Range"] = content_range
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.route("/api/video")
def video():
    u = (request.args.get("u") or "").strip()
    ref = (request.args.get("ref") or "").strip()
    if not u.startswith(("http://", "https://")):
        return jsonify(ok=False, error="bad url"), 400
    return _proxy(u, ref, timeout=120)


@app.route("/api/img")
def img():
    u = (request.args.get("url") or "").strip()
    ref = (request.args.get("ref") or "").strip()
    if not u.startswith(("http://", "https://")):
        return jsonify(ok=False, error="bad url"), 400
    return _proxy(u, ref, timeout=30, cap=6 * 1024 * 1024)


# ------------------------------------------------- click-to-play playlist proxy
# For HLS videos the browser can't fetch the segments itself (the CDN checks the
# Referer, which the browser can't set). So we serve the .m3u8 back with every
# URI rewritten to go through our own proxy: playlist URIs re-enter /api/playlist
# (which rewrites them too) and segment URIs enter /api/video (which sends the
# Referer). hls.js then plays it as if everything were on our own origin.
def _rewrite_uri(uri: str, base: str, ref: str, force_playlist: bool = False) -> str:
    absu = urllib.parse.urljoin(base, uri)
    is_playlist = force_playlist or absu.split("?")[0].lower().endswith(".m3u8")
    kind = "playlist" if is_playlist else "video"
    return "/api/" + kind + "?u=" + urllib.parse.quote(absu, safe="") \
        + "&ref=" + urllib.parse.quote(ref, safe="")


def _rewrite_playlist(text: str, base: str, ref: str) -> str:
    out = []
    next_is_variant = False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
            continue
        if s.startswith("#"):
            if s.startswith("#EXT-X-STREAM-INF"):
                next_is_variant = True
            if 'URI="' in s:
                s = re.sub(r'URI="([^"]+)"',
                           lambda m: 'URI="' + _rewrite_uri(m.group(1), base, ref) + '"',
                           s)
            out.append(s)
            continue
        # a bare URI line: a variant playlist (right after #EXT-X-STREAM-INF) or a segment
        out.append(_rewrite_uri(s, base, ref, next_is_variant))
        next_is_variant = False
    return "\n".join(out) + "\n"


@app.route("/api/playlist")
def playlist():
    u = (request.args.get("u") or "").strip()
    ref = (request.args.get("ref") or "").strip()
    if not u.startswith(("http://", "https://")):
        return jsonify(ok=False, error="bad url"), 400
    try:
        up = _open_upstream(u, ref, timeout=30)
    except urllib.error.HTTPError as e:
        code = e.code if 400 <= e.code < 500 else 502
        return jsonify(ok=False, error=f"upstream returned {e.code}"), code
    except Exception as e:
        return jsonify(ok=False, error=f"upstream fetch failed: {type(e).__name__}"), 502
    with up:
        text = up.read().decode("utf-8", "replace")
    if not text.lstrip().startswith("#EXTM3U"):
        return jsonify(ok=False, error="not an m3u8 playlist"), 400
    rewritten = _rewrite_playlist(text, u, ref)
    resp = Response(rewritten, mimetype="application/vnd.apple.mpegurl")
    resp.headers["Cache-Control"] = "private, max-age=300"
    return resp


# --------------------------------------------------------- real video download
# For the "save to a folder" flow: instead of proxying the resolved URL (which
# for HLS is only a tiny .m3u8 playlist), let yt-dlp download the actual media
# -- every HLS segment, concatenated into one file (or the progressive MP4) --
# then stream that single file back. The browser writes it to the local folder.
@app.route("/api/download")
def download():
    u = (request.args.get("u") or "").strip()
    ref = (request.args.get("ref") or "").strip() or u
    name = (request.args.get("name") or "").strip()
    if not u.startswith(("http://", "https://")):
        return jsonify(ok=False, error="bad url"), 400
    base = re.sub(r'[\\/:*?"<>|#]+', " ", name).replace(r"\s+", " ").strip()[:120] or "video"
    tmpdir = tempfile.mkdtemp(prefix="vdl_")
    try:
        filepath, ext = download_video(u, ref, tmpdir)
    except Exception as e:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify(ok=False, error=f"download failed: {type(e).__name__}: {e}"), 502
    # record this download in the admin log (best-effort; no-op if no blob store)
    recorded = store.log_download(u,
                       title=(request.args.get("title") or "").strip(),
                       thumb=(request.args.get("thumb") or "").strip(),
                       site=(request.args.get("site") or "").strip(),
                       vid_id=(request.args.get("id") or "").strip())
    size = os.path.getsize(filepath)
    fname = f"{base}.{ext}"

    def gen():
        try:
            with open(filepath, "rb") as f:
                while True:
                    chunk = f.read(128 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    mime = {"mp4": "video/mp4", "webm": "video/webm", "ts": "video/mp2t",
            "m4s": "video/iso.segment"}.get(ext, "application/octet-stream")
    resp = Response(gen(), mimetype=mime)
    resp.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
    resp.headers["X-File-Name"] = fname
    resp.headers["Content-Length"] = str(size)
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Cache-Control"] = "private, max-age=0"
    resp.headers["X-Download-Recorded"] = (
        "yes" if recorded else "failed" if store.enabled() else "disabled")
    return resp


# ------------------------------------------------------------- admin (saved)
# These are gated to the "admin" role by _gate(). The log lives in Vercel Blob
# (see store.py); with no store configured the list is empty and clear reports
# that storage isn't set up.
@app.route("/api/admin/downloads")
def admin_downloads():
    try:
        items = store.list_downloads()
    except store.StorageError as exc:
        return jsonify(ok=False, error=str(exc), storage=True,
                       health=store.health()), 503
    resp = jsonify(ok=True, storage=store.enabled(),
                   items=items, health=store.health())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/admin/storage-test", methods=["POST"])
def storage_test():
    """Full write->read->delete round trip so the admin can confirm the blob
    store and token actually work end to end."""
    return jsonify(result=store.ping())


@app.route("/api/admin/clear", methods=["POST"])
def admin_clear():
    if not store.enabled():
        return jsonify(ok=False,
                       error="no storage configured (set BLOB_READ_WRITE_TOKEN)"), 503
    if not store.clear_downloads():
        return jsonify(ok=False, error=store.health()["detail"]), 503
    return jsonify(ok=True, cleared=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8378"))
    app.run(host="127.0.0.1", port=port, use_reloader=False)

