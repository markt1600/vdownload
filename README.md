# vdownload

[pdownload](https://github.com/markt1600/pdownload), reimagined as a **web app you
deploy to Vercel**. Instead of running a server on your PC and saving to
`C:\pdownload`, you **sign in to the site, pick a folder on your own computer,
and the videos download straight into that folder** — no local install, no
`ffmpeg`, no `C:\pdownload`.

The search and stream-resolution engines are the same ones from `pdownload`
(see `download.py`). The only server-side job is to resolve each video to a
playable URL and to proxy the bytes (so the site's `Referer` is sent and some
CDNs that block other origins still work). **The actual file writing happens in
your browser**, into the folder you chose.

## How it works

- **Deploy to Vercel.** Vercel serves the front-end and runs the small Flask API
  as Functions. The site is a normal `https://` URL.
- **Sign in.** Enter the shared access code (set via the `VD_PASS` environment
  variable) to get a token. Leave `VD_PASS` empty and the site is open.
- **Choose a folder.** Click **“Choose download folder…”** and pick any folder on
  your computer. Your browser then has write access to it for that session.
  *(This uses the browser File System Access API — it works in Chrome/Edge. In
  Firefox/Safari the files still download, but to the default Downloads folder.)*
- **Search or paste URLs.** Search a site (or all of them), tick the videos you
  want, and click **“Download … to folder”** — or use the **Direct URL** tab to
  paste video page URLs. Each video is resolved, streamed through the proxy, and
  written into your chosen folder with a `Title [id].mp4` name.
- **Nothing is stored on the server.** The server only resolves URLs and passes
  media through; the files land on your machine.

## Deploying to Vercel

**Option A — Git (recommended).** Connect this repo in the Vercel dashboard:

1. In [vercel.com](https://vercel.com) → **Add New… → Project**, import the
   `markt1600/vdownload` repo. Vercel auto-detects the Python/Flask app.
2. Set an environment variable **`VD_PASS`** to your access code (any value, or
   leave unset for an open site).
3. **Deploy.** Your site is live at `https://vdownload.vercel.app` (or your own
   domain).

**Option B — Vercel CLI.**

```bat
npm i -g vercel
cd vdownload
vercel        # first run: link the project, it detects Flask
vercel env add VD_PASS     # add your access code
vercel --prod
```

> For large files, the media proxy uses the function’s `maxDuration` (set to
> 300 s in `vercel.json`). On a plan without Fluid Compute the ceiling is lower,
> so very large videos may need a longer-duration plan.

## Running locally (to develop / test)

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
set VD_PASS=mycode      &:: optional; omit for an open local site
python app.py
```

Then open <http://127.0.0.1:8378>. (Use a Chrome/Edge tab for the
“pick a folder” feature.)

## Project layout

| File | Purpose |
|------|---------|
| `app.py` | Flask app: front-end + `/api/config`, `/api/login`, `/api/search`, `/api/stream`, `/api/video`, `/api/img` |
| `download.py` | Copied from `pdownload` — site search parsers + custom yt-dlp extractors |
| `streamlib.py` | `resolve_stream()` + LRU cache (ported from `pdownload/gui.py`) |
| `web/` | Front-end: `index.html`, `app.js`, `styles.css` |
| `requirements.txt` | `flask`, `yt-dlp`, `curl-cffi` |
| `vercel.json` | Function config (`maxDuration`, `memory`) |

## Notes & limits

- **Login** is a single shared access code (`VD_PASS`), not per-user accounts.
- The browser **re-asks for the folder after a page reload** (folder handles
  don’t survive a reload); just click “Choose download folder…” again.
- **Progressive MP4** streams (the common case on these sites) download as a
  single `.mp4`. HLS streams save the `.m3u8` playlist (the browser can’t
  re-mux to MP4 without ffmpeg, which the local `pdownload` CLI still does).
- The server resolves + proxies but does **not** verify/remux; that stays a
  feature of the local `pdownload` CLI.
