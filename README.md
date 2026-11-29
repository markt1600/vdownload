# vdownload

[pdownload](https://github.com/markt1600/pdownload), reimagined as a **web app you
deploy to Vercel**. Instead of running a server on your PC and saving to
`C:\pdownload`, you **sign in to the site, pick a folder on your own computer,
and the videos download straight into that folder** — no local install, no
`ffmpeg`, no `C:\pdownload`.

The search and stream-resolution engines are the same ones from `pdownload`
(see `download.py`). The server's job is to fetch each video's actual media with
`yt-dlp` (a progressive MP4, or every HLS segment concatenated into one file),
sending the site's `Referer` so CDNs that block other origins still work.
**The file is then written in your browser**, into the folder you chose.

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
  paste video page URLs. Each video is downloaded by the server as a real, playable file and
  written into your chosen folder as `Title [id].mp4` (`.ts` for a few MPEG-TS HLS sources).
- **Click to play.** Click any thumbnail (or its ▶) to preview the video right
  in the browser — the server streams it through (progressive MP4, or HLS via
  hls.js) with the site's Referer, so you can watch before you download.
- **Works on a phone too.** On mobile browsers (which can't pick a local folder)
  the same buttons save straight to the device's Downloads folder, and you can tap
  any thumbnail to preview the video before downloading.
- **Nothing is stored on the server.** The server only resolves URLs and passes
  media through; the files land on your machine.

## Environment variables

- `VD_PASS` (optional) — the normal access code. Users sign in with this to
  search and download. Leave it empty (and `ADMIN_PW` empty) to skip the login
  screen entirely.
- `ADMIN_PW` (optional) — the admin access code. Signing in with it opens the
  **Saved downloads** manager (below).
- `NEW_READ_WRITE_TOKEN` (optional) — the Vercel Blob **read/write token** that
  powers the Saved-downloads log. `BLOB_READ_WRITE_TOKEN` / `BLOB_TOKEN` are
  accepted as fallbacks. Without it everything still works; the admin view just
  shows "no storage configured".
- `NEW_STORE_ID` (optional) — the Blob store id (`BLOB_STORE_ID` is also
  accepted, with or without the `store_` prefix). A Vercel read/write token
  already encodes its store; if supplied, this must identify the same store.
  A read-only token cannot save download history.
- `BLOB_ACCESS` (optional, defaults to `private`) — must match the Blob store's
  access setting. Use a **private** store for download history. Existing public
  stores require `public`; their history is publicly accessible and cached
  updates may take time to appear.
- `NEW_WEBHOOK_PUBLIC_KEY` (optional) — not used by the app; Vercel issues it
  for verifying Blob webhooks, but we read/write directly over the REST API.

## Saved downloads (admin)

Every video you download is recorded (its page URL + thumbnail + site + time).
Sign in with `ADMIN_PW` and a **Saved downloads** tab appears, listing what you've
downloaded as a thumbnail grid with a **download** button on each card, plus
**Refresh** and **Clear list**. Use it to re-download a video later instead of
searching for it again.

- Normal users (`VD_PASS`) don't see the tab; only admins do.
- The log lives in a Vercel Blob store as a single JSON document
  (`downloads.json`) — no database needed. Re-downloading the same URL updates
  the entry instead of duplicating it. The newest 2,000 unique URLs are retained.
  Existing `downloads.json` records remain readable. Updates use ETags and retry
  conflicts so concurrent downloads do not overwrite each other's records.
- Setup: in the Vercel dashboard, add a **private** Blob store to the project,
  copy its read/write token, and set `BLOB_READ_WRITE_TOKEN` (or
  `NEW_READ_WRITE_TOKEN`). Redeploy after changing environment variables.
- If downloads aren't showing up: the tab has a **storage health** line and a
  **Test storage** button. Click **Test storage** — it runs a write → read →
  conditional update → read → delete round trip using a unique temporary key
  and reports what's wrong (e.g. "write returned
  HTTP 403" means the token is wrong or not set on that environment).
- A failed history read is shown as an error and never used to replace the
  existing history. A failed history write is logged by the server and shown
  beside the downloaded file; the video download still succeeds. The history
  records server-side download completion, before the browser saves the file.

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

> For large files, the server-side download uses the function’s `maxDuration` (set to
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
| `app.py` | Flask app: front-end + `/api/config`, `/api/login`, `/api/search`, `/api/stream`, `/api/playlist`, `/api/download`, `/api/video`, `/api/img` |
| `download.py` | Copied from `pdownload` — site search parsers + custom yt-dlp extractors |
| `streamlib.py` | `resolve_stream()` + `download_video()` + LRU cache (ported from `pdownload/gui.py`) |
| `store.py` | Saved-downloads log via the Vercel Blob REST API (no extra dependency) |
| `web/` | Front-end: `index.html`, `app.js`, `styles.css` |
| `requirements.txt` | `flask`, `yt-dlp`, `curl-cffi` |
| `vercel.json` | Function config (`maxDuration`, `memory`) |

## Testing download history

Run `python -m unittest discover -s tests -v` after installing requirements.
Tests use a fake Blob HTTP transport and Flask's test client; no real tokens,
media downloads, or production writes are needed. They cover both login roles,
record creation and updates, concurrent writes, failed/corrupt reads, clearing,
and storage-test cleanup. After deploying, use **Test storage** and download a
video with `VD_PASS`, then sign in with `ADMIN_PW` and refresh the saved list.

## Notes & limits

- **Login** is a single shared access code (`VD_PASS`), not per-user accounts.
- The browser **re-asks for the folder after a page reload** (folder handles
  don’t survive a reload); just click “Choose download folder…” again.
- Both **progressive MP4** and **HLS** videos download as one real, playable
  file: the server uses `yt-dlp` to fetch a progressive MP4 directly, or to pull
  every HLS segment and concatenate it. Most are `.mp4`; a few MPEG-TS HLS
  sources produce `.ts`. ffmpeg is used only if present (to merge/remux DASH);
  otherwise the best single-file format is chosen, so no ffmpeg is required to
  deploy.
- The server does the downloading and concatenation but does **not** verify the
  result; that stays a feature of the local `pdownload` CLI.
- If a **preview or download** fails with “no playable format” / “No video
  formats found”, it is usually **temporary** — the site intermittently serves an
  age-gate or a variant page (this happens a lot on PornHub) — so the server
  automatically retries a couple of times before giving up. It can also mean the
  video is premium, region-locked, or was removed; just try again in a moment.
