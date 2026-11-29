// vdownload front-end.
//
// The whole "download to a local folder" flow runs in the browser: the user
// picks a folder on their own computer (File System Access API) and, for each
// chosen video, the page asks the server to resolve the stream, fetches the
// bytes through the server's media proxy (so the site's Referer is sent), and
// writes the file into the chosen folder. Nothing is stored on the server.
"use strict";

const $ = (s) => document.querySelector(s);
const state = {
  token: localStorage.getItem("vd_token") || "",
  dirHandle: null,      // FileSystemDirectoryHandle for the chosen local folder
  config: null,
  role: "",             // "user" | "admin" (from /api/config)
  items: [],            // current search results
  downloading: false,
  tab: "search",        // active tab name
};

// ------------------------------------------------------------------- helpers
function authHeaders() {
  const h = { "Accept": "application/json" };
  if (state.token) h["Authorization"] = "Bearer " + state.token;
  return h;
}

async function api(path, opts = {}) {
  const o = { method: opts.method || "GET", headers: authHeaders() };
  if (opts.body !== undefined) {
    o.headers["Content-Type"] = "application/json";
    o.body = JSON.stringify(opts.body);
  }
  const r = await fetch(path, o);
  let data = {};
  try { data = await r.json(); } catch (e) { /* not json */ }
  if (r.status === 401 && !path.startsWith("/api/login")) {
    showLogin(data.error);
    throw new Error("unauthorized");
  }
  if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
  return data;
}

function show(el, on) { el.classList.toggle("hidden", !on); }

function showLogin(err) {
  $("#login-err").textContent = err || "";
  show($("#login"), true);
  show($("#app"), false);
}

function showApp() {
  show($("#login"), false);
  show($("#app"), true);
  applyRole();
}

function fmtBytes(n) {
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, v = n;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return v.toFixed(v >= 100 || i === 0 ? 0 : 1) + " " + u[i];
}

// Where downloads land: a chosen local folder (File System Access API) on
// desktop, or the device's Downloads on phones / browsers without that API.
function saveDest() {
  return window.showDirectoryPicker ? "to folder" : "to device";
}

// Mobile / browsers without the File System Access API can't write into a
// chosen folder, so hide the folder controls and make the download buttons say
// "to device" instead of "to folder". Runs once at startup.
function applyDeviceMode() {
  const fs = !!window.showDirectoryPicker;
  const dest = fs ? "to folder" : "to device";
  const fb = document.querySelector(".folderbox");
  if (fb) fb.style.display = fs ? "" : "none";
  const se = document.getElementById("skip-existing");
  if (se && se.closest) se.closest("label").style.display = fs ? "" : "none";
  const pd = document.getElementById("player-dl");
  if (pd) pd.textContent = "\u25bc Download " + dest;
  const dd = document.getElementById("dl-direct");
  if (dd) dd.textContent = "Download " + dest;
  const ds = document.getElementById("dl-selected");
  if (ds) ds.textContent = "Download selected " + dest;
}

// --------------------------------------------------------------------- login
async function doLogin() {
  $("#login-err").textContent = "";
  try {
    const r = await api("/api/login", { method: "POST", body: { pass: $("#pass").value } });
    state.token = r.token || "";
    if (state.token && state.token !== "open") localStorage.setItem("vd_token", state.token);
    else localStorage.removeItem("vd_token");
    await loadConfig();
    showApp();
  } catch (e) {
    $("#login-err").textContent = e.message || "login failed";
  }
}

async function loadConfig() {
  state.config = await api("/api/config");
  state.role = state.config.role || "";
  const siteSel = $("#site");
  siteSel.innerHTML = "";
  const all = document.createElement("option");
  all.value = "all"; all.textContent = "All sites"; siteSel.appendChild(all);
  for (const s of state.config.sites) {
    const o = document.createElement("option");
    o.value = s; o.textContent = s; siteSel.appendChild(o);
  }
  const sh = $("#shown"); sh.innerHTML = "";
  for (const n of state.config.search_shown_options) {
    const o = document.createElement("option");
    o.value = String(n); o.textContent = "show " + n; sh.appendChild(o);
  }
  sh.value = String(state.config.search_shown);
  const md = $("#mindur");
  for (const d of state.config.min_durations) {
    const o = document.createElement("option");
    o.value = d; o.textContent = "min " + d; md.appendChild(o);
  }
}

function clearResults() {
  state.items = [];
  $("#results").innerHTML = "";
  $("#count").textContent = "";
  $("#search-status").textContent = "";
  $("#dl-list").innerHTML = "";
  $("#dl-status").textContent = "";
  const savedGrid = $("#saved-results");
  if (savedGrid) {
    savedGrid.innerHTML = "";
    $("#saved-count").textContent = "";
    $("#saved-status").textContent = "";
    const ss = $("#saved-storage");
    if (ss) { ss.textContent = ""; ss.className = "status storage"; }
  }
  const selAll = $("#sel-all");
  if (selAll) selAll.checked = false;
  const dlSel = $("#dl-selected");
  if (dlSel) { dlSel.disabled = true; dlSel.textContent = "Download selected " + saveDest(); }
}

async function doLogout() {
  try { await api("/api/logout", { method: "POST" }); } catch (e) { /* ignore */ }
  localStorage.removeItem("vd_token");
  state.token = "";
  clearResults();
  closePlayer();
  showLogin();
}

// -------------------------------------------------- folder picker (FS Access API)
async function pickFolder() {
  if (!window.showDirectoryPicker) {
    alert("This browser can't pick a specific local folder.\n\nUse Chrome or Edge (on a secure https site) to choose exactly where files go. In other browsers files still download, but to the default Downloads folder.");
    return;
  }
  try {
    const handle = await window.showDirectoryPicker({ mode: "readwrite" });
    state.dirHandle = handle;
    $("#folder-name").textContent = handle.name;
    $("#pick-folder").textContent = "Change download folder";
  } catch (e) {
    if (e && e.name === "AbortError") return;
    console.error(e);
  }
}

async function ensureFolder() {
  if (!state.dirHandle) { await pickFolder(); return !!state.dirHandle; }
  if (state.dirHandle.requestPermission) {
    try {
      const p = await state.dirHandle.requestPermission({ mode: "readwrite" });
      if (p !== "granted") { state.dirHandle = null; return false; }
    } catch (e) { /* keep the handle; the write may still work */ }
  }
  return true;
}

async function listFolderFiles() {
  const names = new Set();
  if (!state.dirHandle) return names;
  try {
    for await (const [name, handle] of state.dirHandle.entries()) {
      if (handle.kind === "file") names.add(name);
    }
  } catch (e) { console.error(e); }
  return names;
}

// --------------------------------------------------------------------- search
async function doSearch() {
  const btn = $("#search-btn");
  btn.disabled = true;
  $("#search-status").textContent = "Searching\u2026";
  const body = {
    site: $("#site").value,
    query: $("#q").value.trim(),
    sort: $("#sort").value,
    shown: parseInt($("#shown").value, 10) || 25,
    min_duration: $("#mindur").value || null,
    strict: $("#strict").checked,
  };
  try {
    const r = await api("/api/search", { method: "POST", body });
    state.items = r.items || [];
    renderResults();
    $("#search-status").textContent =
      `${r.items.length} shown \u00b7 pool of ${r.pool_size} on ${r.site}`;
  } catch (e) {
    $("#search-status").textContent = "error: " + e.message;
  } finally {
    btn.disabled = false;
  }
}

function thumbUrl(item) {
  if (!item.thumb) return "";
  const ref = item.url || "";
  return "/api/img?url=" + encodeURIComponent(item.thumb) +
    (ref ? "&ref=" + encodeURIComponent(ref) : "");
}

function fmtViews(v) {
  if (!v) return "";
  return v >= 1e6 ? (v / 1e6).toFixed(1) + "M"
    : v >= 1e3 ? (v / 1e3).toFixed(1) + "k"
    : String(v);
}

function renderResults() {
  const grid = $("#results");
  grid.innerHTML = "";
  $("#count").textContent = state.items.length ? state.items.length + " results" : "";
  $("#dl-selected").disabled = !state.items.length;
  $("#dl-selected").classList.remove("ready");
  const selAll = $("#sel-all"); selAll.checked = false;
  state.items.forEach((it, i) => {
    const card = document.createElement("div"); card.className = "card";
    const thumb = document.createElement("div"); thumb.className = "thumb";
    if (it.thumb) {
      const img = document.createElement("img");
      img.loading = "lazy"; img.alt = it.title || "";
      img.src = thumbUrl(it);
      img.onerror = () => { img.style.opacity = 0.25; };
      thumb.appendChild(img);
    }
    const dur = document.createElement("span");
    dur.className = "dur"; dur.textContent = it.duration || "";
    thumb.appendChild(dur);
    makeThumbPlay(thumb, it);
    card.appendChild(thumb);

    const body = document.createElement("div"); body.className = "cardbody";
    const title = document.createElement("div");
    title.className = "title"; title.textContent = it.title || "(untitled)";
    title.title = it.url || "";
    body.appendChild(title);
    const meta = document.createElement("div"); meta.className = "meta";
    meta.textContent = [it.site, fmtViews(it.views) ? fmtViews(it.views) + " views" : "", it.age]
      .filter(Boolean).join(" \u00b7 ");
    body.appendChild(meta);
    const row = document.createElement("div"); row.className = "row";
    const chk = document.createElement("input");
    chk.type = "checkbox"; chk.className = "pick"; chk.dataset.i = String(i);
    row.appendChild(chk);
    const dlnow = document.createElement("button");
    dlnow.className = "ghost small"; dlnow.textContent = "\u2193 this one";
    dlnow.onclick = () => downloadItems([it]);
    row.appendChild(dlnow);
    body.appendChild(row);
    card.appendChild(body);
    grid.appendChild(card);
  });
  grid.querySelectorAll(".pick").forEach((c) => { c.onchange = updateSelCount; });
  selAll.onchange = () => {
    grid.querySelectorAll(".pick").forEach((c) => { c.checked = selAll.checked; });
    updateSelCount();
  };
}

function selectedItems() {
  return [...document.querySelectorAll("#results .pick:checked")]
    .map((c) => state.items[parseInt(c.dataset.i, 10)])
    .filter(Boolean);
}

function updateSelCount() {
  const n = selectedItems().length;
  const btn = $("#dl-selected");
  btn.disabled = n === 0;
  btn.classList.toggle("ready", n > 0);
  btn.textContent =
    n ? `Download ${n} ${saveDest()}` : `Download selected ${saveDest()}`;
}

// ------------------------------------------------------------- download to folder
// Base filename (no extension); the server appends the real one (.mp4/.ts/...)
// and returns it via the X-File-Name header.
function makeBaseName(item) {
  let base = (item.title || item.id || "video").trim();
  base = base.replace(/[\\/:*?"<>|#]+/g, " ").replace(/\s+/g, " ").trim().slice(0, 120);
  return item.id ? base + " [" + item.id + "]" : base;
}

// Fetch a full video through the server's real-download endpoint and stream the
// bytes straight into a file in the chosen folder (no big in-memory Blob).
// Returns { fname, size }.
async function downloadToFile(dirHandle, fallbackName, url, onProgress) {
  const resp = await fetch(url, { headers: authHeaders() });
  if (!resp.ok) {
    let msg = "HTTP " + resp.status;
    try { const j = await resp.json(); if (j.error) msg = j.error; } catch (e) { /* ignore */ }
    throw new Error(msg);
  }
  const total = parseInt(resp.headers.get("Content-Length") || "0", 10);
  const fname = resp.headers.get("X-File-Name") || fallbackName;
  const fh = await dirHandle.getFileHandle(fname, { create: true });
  const w = await fh.createWritable();
  const reader = resp.body.getReader();
  let got = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    await w.write(value);
    got += value.length;
    if (onProgress) onProgress(got, total || 0);
  }
  await w.close();
  return { fname, size: got, historyFailed: resp.headers.get("X-Download-Recorded") === "failed" };
}

// Build the /api/download query string for an item (shared by the folder and
// device download paths).
function dlUrl(it, base) {
  return "/api/download?u=" + encodeURIComponent(it.url) +
    "&ref=" + encodeURIComponent(it.url) +
    "&name=" + encodeURIComponent(base) +
    "&title=" + encodeURIComponent(it.title || "") +
    "&site=" + encodeURIComponent(it.site || "") +
    "&thumb=" + encodeURIComponent(it.thumb || "") +
    "&id=" + encodeURIComponent(it.id || "");
}

// Device/mobile download: stream the bytes in (for the progress bar), then
// trigger a normal browser download so the file lands on the user's device.
// Used when the File System Access API (a chosen local folder) isn't available.
async function downloadToDevice(base, url, onProgress) {
  const resp = await fetch(url, { headers: authHeaders() });
  if (!resp.ok) {
    let msg = "HTTP " + resp.status;
    try { const j = await resp.json(); if (j.error) msg = j.error; } catch (e) { /* ignore */ }
    throw new Error(msg);
  }
  const total = parseInt(resp.headers.get("Content-Length") || "0", 10);
  const fname = resp.headers.get("X-File-Name") || base + ".mp4";
  const chunks = [];
  let got = 0;
  const reader = resp.body.getReader();
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    got += value.length;
    if (onProgress) onProgress(got, total || 0);
  }
  const blob = new Blob(chunks, { type: resp.headers.get("Content-Type") || "video/mp4" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = fname;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 4000);
  return { fname, historyFailed: resp.headers.get("X-Download-Recorded") === "failed" };
}

async function downloadItems(items) {
  if (state.downloading || !items.length) return;
  const useFS = !!window.showDirectoryPicker;
  if (useFS && !(await ensureFolder())) return;
  state.downloading = true;
  $("#dl-list").innerHTML = "";
  const dlStatus = $("#dl-status");
  const dest = useFS ? `\u201c${state.dirHandle.name}\u201d` : "your device";
  dlStatus.textContent = `Downloading ${items.length} video(s) into ${dest}\u2026`;

  const skipExisting = useFS && $("#skip-existing").checked;
  let existing = skipExisting ? await listFolderFiles() : new Set();
  let done = 0, failed = 0, skipped = 0;
  for (const it of items) {
    const row = addDlRow(it);
    const base = makeBaseName(it);
    const predName = base + ".mp4";   // best-effort name for the skip-existing check
    try {
      if (skipExisting && existing.has(predName)) {
        setRow(row, "skipped (already in folder)", 100);
        skipped++; continue;
      }
      setRow(row, "downloading\u2026", 0);
      const url = dlUrl(it, base);
      if (useFS) {
        const { fname, size, historyFailed } = await downloadToFile(state.dirHandle, predName, url,
          (got, total) => setRowProgress(row, got, total));
        existing.add(fname);
        setRow(row, "saved \u2713 " + fmtBytes(size) + "  \u2192  " + fname +
          (historyFailed ? " (download history could not be saved)" : ""), 100);
      } else {
        const { fname, historyFailed } = await downloadToDevice(base, url,
          (got, total) => setRowProgress(row, got, total));
        setRow(row, "saved \u2713 \u2192 " + fname +
          (historyFailed ? " (download history could not be saved)" : ""), 100);
      }
      done++;
    } catch (e) {
      setRow(row, "error: " + e.message, 0);
      failed++;
    }
  }
  state.downloading = false;
  const parts = [`${done} saved`];
  if (skipped) parts.push(`${skipped} skipped`);
  if (failed) parts.push(`${failed} failed`);
  dlStatus.textContent = `Finished \u2014 ${parts.join(", ")} \u2014 in ${dest}.`;
  if (state.tab === "saved") loadSaved();
}

function addDlRow(it) {
  const el = document.createElement("div"); el.className = "dlrow";
  const t = document.createElement("div");
  t.className = "dltitle"; t.textContent = it.title || it.url || "video";
  const bar = document.createElement("div"); bar.className = "dlbar";
  const fill = document.createElement("div"); fill.className = "dlfill";
  bar.appendChild(fill);
  const note = document.createElement("div"); note.className = "dlnote muted";
  el.appendChild(t); el.appendChild(bar); el.appendChild(note);
  $("#dl-list").appendChild(el);
  return { el, fill, note };
}

function setRow(row, status, pct) {
  row.note.textContent = status;
  row.el.className = "dlrow " + status.split(" ")[0];
  if (typeof pct === "number") row.fill.style.width = pct + "%";
}

function setRowProgress(row, got, total) {
  const pct = total ? Math.min(100, (got / total) * 100) : 0;
  row.fill.style.width = pct + "%";
  row.note.textContent = total
    ? `downloading ${fmtBytes(got)} / ${fmtBytes(total)}`
    : `downloading ${fmtBytes(got)}`;
}

// ----------------------------------------------------------------- direct tab
function parseDirectUrls() {
  return $("#direct-urls").value.split(/\r?\n/)
    .map((s) => s.trim()).filter((s) => /^https?:\/\//.test(s));
}

async function doDirect() {
  const urls = parseDirectUrls();
  if (!urls.length) {
    $("#dl-status").textContent = "Paste at least one http(s) video URL (one per line).";
    return;
  }
  const items = urls.map((u) => ({ url: u, title: u, id: "" }));
  await downloadItems(items);
}

// ----------------------------------------------------------------------- tabs
function activateTab(which) {
  state.tab = which;
  document.querySelectorAll(".tab").forEach((t) =>
    t.classList.toggle("active", t.dataset.tab === which));
  show($("#tab-search"), which === "search");
  show($("#tab-direct"), which === "direct");
  show($("#tab-saved"), which === "saved");
  if (which === "saved") loadSaved();
}

function initTabs() {
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.onclick = () => activateTab(tab.dataset.tab);
  });
}

// --------------------------------------------------------- admin: saved list
function applyRole() {
  const isAdmin = state.role === "admin";
  const savedTab = document.querySelector('.tab[data-tab="saved"]');
  if (savedTab) savedTab.classList.toggle("hidden", !isAdmin);
  activateTab(isAdmin ? "saved" : "search");
}

function fmtDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  return d.toLocaleDateString() + " " +
    d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

async function loadSaved() {
  if (state.role !== "admin") return;
  const status = $("#saved-status");
  status.textContent = "Loading\u2026";
  try {
    const r = await api("/api/admin/downloads");
    renderSaved(r.items || [], r.storage, r.health);
    status.textContent = "";
  } catch (e) {
    status.textContent = "error: " + e.message;
    $("#saved-results").innerHTML = "";
    $("#saved-count").textContent = "";
    setStorageLine({ enabled: true, ok: false, detail: e.message });
  }
}

function renderSaved(items, storage, health) {
  const grid = $("#saved-results");
  grid.innerHTML = "";
  const count = $("#saved-count");
  setStorageLine(health);
  if (!storage) {
    count.textContent = "";
    const d = document.createElement("div");
    d.className = "muted";
    d.textContent = "No storage configured yet. Set BLOB_READ_WRITE_TOKEN and BLOB_STORE_ID for your private Blob store to enable the saved-downloads list.";
    grid.appendChild(d);
    return;
  }
  count.textContent = items.length ? items.length + " saved" : "";
  if (!items.length) {
    const d = document.createElement("div");
    d.className = "muted";
    d.textContent = "Nothing saved yet. Videos you download will appear here.";
    grid.appendChild(d);
    return;
  }
  items.forEach((it) => {
    const card = document.createElement("div"); card.className = "card";
    const thumb = document.createElement("div"); thumb.className = "thumb";
    if (it.thumb) {
      const img = document.createElement("img");
      img.loading = "lazy"; img.alt = it.title || "";
      img.src = thumbUrl(it);
      img.onerror = () => { img.style.opacity = 0.25; };
      thumb.appendChild(img);
    }
    makeThumbPlay(thumb, it);
    card.appendChild(thumb);
    const body = document.createElement("div"); body.className = "cardbody";
    const title = document.createElement("div");
    title.className = "title"; title.textContent = it.title || it.url || "(untitled)";
    title.title = it.url || "";
    body.appendChild(title);
    const meta = document.createElement("div"); meta.className = "meta";
    meta.textContent = [it.site, fmtDate(it.added_at)].filter(Boolean).join(" \u00b7 ");
    body.appendChild(meta);
    const row = document.createElement("div"); row.className = "row";
    const dlnow = document.createElement("button");
    dlnow.className = "ghost small"; dlnow.textContent = "\u2193 download";
    dlnow.onclick = () => downloadItems([it]);
    row.appendChild(dlnow);
    body.appendChild(row);
    card.appendChild(body);
    grid.appendChild(card);
  });
}

function setStorageLine(health) {
  const el = $("#saved-storage");
  if (!el) return;
  if (!health) { el.textContent = ""; el.className = "status storage"; return; }
  if (!health.enabled) {
    el.className = "status storage warn";
    el.textContent = "Storage: not configured \u2014 set BLOB_READ_WRITE_TOKEN and BLOB_STORE_ID to track downloads.";
    return;
  }
  const tok = health.token ? " \u00b7 token " + health.token : "";
  if (health.ok) {
    el.className = "status storage ok";
    el.textContent = "Storage: OK \u00b7 " + (health.detail || "read OK") + tok;
  } else {
    el.className = "status storage warn";
    el.textContent = "Storage: problem \u2014 " + (health.detail || "unknown") +
      ". Downloads may not be saved yet. Try \u201cTest storage\u201d." + tok;
  }
}

async function testStorage() {
  if (state.role !== "admin") return;
  const el = $("#saved-storage");
  el.className = "status storage";
  el.textContent = "Testing storage\u2026";
  try {
    const r = await api("/api/admin/storage-test", { method: "POST" });
    const res = r.result || {};
    if (res.ok) {
      el.className = "status storage ok";
      el.textContent = "Storage: OK \u00b7 " + (res.detail || "write + read OK") + (res.url ? " \u00b7 " + res.url : "");
    } else {
      el.className = "status storage warn";
      el.textContent = "Storage: problem \u2014 " + (res.detail || "unknown");
    }
  } catch (e) {
    el.className = "status storage warn";
    el.textContent = "Storage test failed: " + e.message;
  }
}

async function clearSaved() {
  if (state.role !== "admin") return;
  if (!confirm("Clear the entire saved-downloads list?")) return;
  const status = $("#saved-status");
  status.textContent = "Clearing\u2026";
  try {
    await api("/api/admin/clear", { method: "POST" });
    status.textContent = "";
    await loadSaved();
  } catch (e) {
    status.textContent = "error: " + e.message;
  }
}

// ------------------------------------------------------------ click to play
let playerItem = null;    // item currently in the player modal
let hlsInstance = null;   // active Hls.js instance (HLS videos only)

function makeThumbPlay(thumbEl, item) {
  thumbEl.style.cursor = "pointer";
  const btn = document.createElement("button");
  btn.className = "playbtn";
  btn.title = "Play";
  btn.innerHTML = "&#9654;";
  btn.onclick = (e) => { e.stopPropagation(); playVideo(item); };
  thumbEl.appendChild(btn);
  thumbEl.onclick = () => playVideo(item);
}

function teardownHls() {
  if (hlsInstance) { try { hlsInstance.destroy(); } catch (e) { /* ignore */ } hlsInstance = null; }
}

async function playVideo(item) {
  if (!item || !item.url) return;
  playerItem = item;
  const overlay = $("#player-overlay");
  const video = $("#player");
  const status = $("#player-status");
  $("#player-title").textContent = item.title || item.url;
  show(overlay, true);
  status.textContent = "Loading\u2026";
  teardownHls();
  video.pause();
  try {
    const res = await api("/api/stream", { method: "POST", body: { url: item.url } });
    if (res.error) throw new Error(res.error);
    if (res.title) $("#player-title").textContent = res.title;
    if (res.hls) {
      if (window.Hls && window.Hls.isSupported()) {
        const src = "/api/playlist?u=" + encodeURIComponent(res.url) +
          "&ref=" + encodeURIComponent(item.url);
        const hls = new Hls({ maxBufferLength: 30 });
        hls.on(Hls.Events.ERROR, (_e, data) => {
          if (!data.fatal) return;
          status.textContent = "Playback problem: " + (data.details || data.type || "error");
          if (data.type === Hls.ErrorTypes.NETWORK_ERROR) hls.startLoad();
          else if (data.type === Hls.ErrorTypes.MEDIA_ERROR) hls.recoverMediaError();
        });
        hls.loadSource(src);
        hls.attachMedia(video);
        hlsInstance = hls;
      } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
        video.src = res.url;   // native HLS (e.g. Safari)
      } else {
        throw new Error("HLS playback isn't supported in this browser");
      }
    } else {
      video.src = "/api/video?u=" + encodeURIComponent(res.url) +
        "&ref=" + encodeURIComponent(item.url);
    }
    status.textContent = "";
    const p = video.play();
    if (p && p.catch) p.catch(() => { /* autoplay was blocked; user can press play */ });
  } catch (e) {
    status.textContent = "error: " + e.message;
  }
}

function closePlayer() {
  teardownHls();
  const video = $("#player");
  video.pause();
  try { video.removeAttribute("src"); video.load(); } catch (e) { /* ignore */ }
  show($("#player-overlay"), false);
  $("#player-status").textContent = "";
  playerItem = null;
}

// ----------------------------------------------------------------------- boot
function wire() {
  $("#login-btn").onclick = doLogin;
  $("#pass").addEventListener("keydown", (e) => { if (e.key === "Enter") doLogin(); });
  $("#logout-btn").onclick = doLogout;
  $("#pick-folder").onclick = pickFolder;
  $("#search-btn").onclick = doSearch;
  $("#q").addEventListener("keydown", (e) => { if (e.key === "Enter") doSearch(); });
  $("#dl-selected").onclick = () => downloadItems(selectedItems());
  $("#dl-direct").onclick = doDirect;
  $("#saved-refresh").onclick = loadSaved;
  $("#saved-clear").onclick = clearSaved;
  $("#saved-ping").onclick = testStorage;
  $("#player-close").onclick = closePlayer;
  $("#player-dl").onclick = () => { if (playerItem) downloadItems([playerItem]); };
  $("#player-overlay").addEventListener("click", (e) => {
    if (e.target === $("#player-overlay")) closePlayer();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("#player-overlay").classList.contains("hidden")) closePlayer();
  });
  applyDeviceMode();
  initTabs();
}

async function boot() {
  if (state.token) {
    try { await loadConfig(); showApp(); return; } catch (e) { /* fall to login */ }
  }
  showLogin();
}

wire();
boot();

