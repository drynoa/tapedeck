"use strict";
// ---------------------------------------------------------------- state
const S = {
  tracks: {},          // id -> [artist, title, album, year, duration, format, cover]
  playlists: [],       // youtube-derived: {id,title,kind,tracks,total}
  plById: {},
  user: {},            // user playlists: id -> {name, tracks}
  queue: [],           // ids in play order
  qi: -1,              // index into queue
  context: [],         // the list the queue came from (unshuffled)
  contextName: "",
  shuffle: localStorage.getItem("shuffle") !== "0",
  urlCache: {},        // id -> {url, exp}
};
const $ = (s, el = document) => el.querySelector(s);
const audio = $("#audio");
const A = 0, T = 1, AL = 2, Y = 3, D = 4, F = 5, C = 6, OR = 10;
// Years: the song's first release (MusicBrainz, or a year in the video title) and this copy's.
const copyYear = t => (String(t[Y] || "").match(/^\d{4}/) || [""])[0];
const origYear = t => (t[OR] && t[OR][0]) || copyYear(t);
function yearText(t) {
  const [oy, src, kind, ysrc] = t[OR] || [], y = copyYear(t);
  if (oy) return `first released ${oy}; this copy: ${y}${kind && kind !== "album" ? " " + kind : ""}`;
  if (y && ysrc === "youtube") return `${y} (YouTube date)`;
  return y;
}
function yearTitle(t) {
  const [oy, src, , ysrc] = t[OR] || [];
  if (oy && src === "title") return "First-release year taken from the YouTube video title; no MusicBrainz match";
  if (oy) return "First release of this song by this artist on MusicBrainz (earliest of all its recordings)";
  if (ysrc === "youtube") return "No MusicBrainz match: this is the date YouTube has, often just the upload year";
  return "";
}

// ---------------------------------------------------------------- utils
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat()) if (k != null) el.append(k instanceof Node ? k : String(k));
  return el;
}
const fmtTime = s => { s = Math.max(0, Math.round(s || 0)); const m = Math.floor(s / 60);
  return s >= 3600 ? `${Math.floor(m / 60)}:${String(m % 60).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`
                   : `${m}:${String(s % 60).padStart(2, "0")}`; };
const fmtBytes = b => { const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
  while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; } return `${b.toFixed(i > 1 ? 1 : 0)} ${u[i]}`; };
const fmtNum = n => n.toLocaleString();
const norm = s => (s || "").normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase();
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(toast.t); toast.t = setTimeout(() => (t.hidden = true), 2200); }
function shuffled(a) { a = a.slice(); for (let i = a.length - 1; i > 0; i--) {
  const j = Math.floor(Math.random() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; } return a; }

async function api(path, opts = {}) {
  const r = await fetch(path, { credentials: "same-origin",
    headers: opts.body ? { "Content-Type": "application/json" } : {}, ...opts });
  if (r.status === 401 && path !== "/api/login") { showLogin(); throw new Error("login required"); }
  if (!r.ok) { let m = r.statusText; try { m = (await r.json()).detail || m; } catch {} throw new Error(m); }
  return r.json();
}
const coverUrl = id => `/api/cover/${encodeURIComponent(id)}`;
function coverImg(id, cls) {
  const t = S.tracks[id];
  return t && t[C] ? h("img", { src: coverUrl(id), loading: "lazy", alt: "", class: cls })
                   : h("div", { class: "ph " + (cls || "") });
}

// ---------------------------------------------------------------- auth
function showLogin() { $("#app").hidden = true; $("#login").hidden = false; audio.pause();
  $("#login-form").username.focus(); }
$("#login-form").addEventListener("submit", async e => {
  e.preventDefault();
  const f = e.target; $("#login-error").textContent = "";
  try {
    await api("/api/login", { method: "POST",
      body: JSON.stringify({ username: f.username.value, password: f.password.value }) });
    f.password.value = ""; await boot();
  } catch (err) { $("#login-error").textContent = err.message; }
});
$("#logout").addEventListener("click", async () => { await api("/api/logout", { method: "POST" }); showLogin(); });

// ---------------------------------------------------------------- boot
async function boot() {
  const [cat, user] = await Promise.all([api("/api/catalog"), api("/api/user-playlists")]);
  S.tracks = cat.tracks; S.playlists = cat.playlists; S.user = user;
  S.plById = Object.fromEntries(S.playlists.map(p => [p.id, p]));
  S.searchIndex = Object.entries(S.tracks).map(([id, t]) => [id, norm(`${t[A]} ${t[T]} ${t[AL]}`)]);
  buildAlbumIndex();
  $("#login").hidden = true; $("#app").hidden = false;
  $("#count-all").textContent = fmtNum(Object.keys(S.tracks).length);
  if (!location.hash && localStorage.getItem("lastView")) history.replaceState(null, "", localStorage.getItem("lastView"));
  renderNav(); route();
  restoreSession();
  api("/api/suggest").then(x => { S.suggest = x; if ((location.hash || "").startsWith("#/p/")) route(); }).catch(() => {});
}
function renderNav() {
  const item = (href, label, count, nav) => h("a", { href, class: "nav-item", "data-nav": nav },
    h("span", {}, label), h("span", { class: "muted small" }, count));
  $("#nav-user").replaceChildren(...Object.entries(S.user).map(([id, p]) =>
    item(`#/u/${id}`, p.name, p.tracks.length, "u/" + id)));
  if (!Object.keys(S.user).length) $("#nav-user").append(h("div", { class: "muted small", style: "padding:4px 8px" }, "None yet: use + or a track's ⋯ menu"));
  $("#nav-themed").replaceChildren(...S.playlists.filter(p => p.kind === "themed").map(p =>
    item(`#/p/${p.id}`, p.title, p.tracks.length, "p/" + p.id)));
  $("#nav-unthemed").replaceChildren(...S.playlists.filter(p => p.kind !== "themed").map(p =>
    item(`#/p/${p.id}`, p.title, `${p.tracks.length}/${p.total}`, "p/" + p.id)));
  markNav();
}
function markNav() {
  const cur = location.hash.slice(2) || "all";
  document.querySelectorAll(".nav-item").forEach(a => a.classList.toggle("active", a.dataset.nav === cur));
}

// ---------------------------------------------------------------- routing / views
window.addEventListener("hashchange", route);
function route() {
  const [kind, id] = (location.hash.slice(2) || "all").split("/");
  markNav();
  const main = $("#main"); main.scrollTop = 0;
  if (kind === "p" && S.plById[id]) { const p = S.plById[id];
    viewList(p.title, p.kind === "themed" ? "Playlist" : "Index-only playlist", p.tracks,
      { pid: p.id, sub: p.kind === "themed" ? `${fmtNum(p.tracks.length)} tracks`
                                 : `${fmtNum(p.tracks.length)} of ${fmtNum(p.total)} tracks downloaded` });
  } else if (kind === "u" && S.user[id]) { const p = S.user[id];
    viewList(p.name, "My playlist", p.tracks, { userId: id, sub: `${fmtNum(p.tracks.length)} tracks` });
  } else if (kind === "storage") viewStorage();
  else if (kind === "status") viewStatus();
  else if (kind === "sources") viewSources();
  else if (kind === "search") viewSearch(decodeURIComponent(id || ""));
  else if (kind === "queue") renderQueue();
  else viewList("All tracks", "Library", Object.keys(S.tracks).sort((a, b) =>
      (S.tracks[a][A] || "").localeCompare(S.tracks[b][A] || "") || (S.tracks[a][T] || "").localeCompare(S.tracks[b][T] || "")),
    { sub: `${fmtNum(Object.keys(S.tracks).length)} tracks` });
  if (kind !== "search" && document.activeElement !== $("#search")) main.focus({ preventScroll: true });
}

function heroArt(ids) {
  const withCover = ids.filter(id => S.tracks[id]?.[C]).slice(0, 4);
  const art = h("div", { class: "art" + (withCover.length < 4 ? " single" : "") });
  (withCover.length >= 4 ? withCover : withCover.slice(0, 1)).forEach(id =>
    art.append(h("img", { src: coverUrl(id), alt: "", loading: "lazy" })));
  return art;
}

function viewList(title, kind, ids, opt = {}) {
  ids = ids.filter(id => S.tracks[id]);
  const tt = trackTable(ids, title, opt);
  const actions = h("div", { class: "actions" },
    h("button", { class: "btn primary", onclick: () => playList(tt.visible(), 0, tt.label(), "shuffle") }, "▶ Shuffle play"),
    h("button", { class: "btn", onclick: () => playList(tt.visible(), 0, tt.label(), "ordered") }, "Play in order"));
  if (opt.userId) {
    actions.append(
      h("button", { class: "btn", onclick: () => renamePlaylist(opt.userId) }, "Rename"),
      h("button", { class: "btn", onclick: () => deletePlaylist(opt.userId) }, "Delete"));
  }
  const hero = h("div", { class: "hero" }, heroArt(ids),
    h("div", {}, h("div", { class: "kind" }, kind), h("h1", {}, title),
      h("div", { class: "muted" }, opt.sub || ""), actions));
  const sg = opt.pid && S.suggest?.[opt.pid];
  const panel = h("div", { class: "sg-wrap" });
  if (sg) actions.append(h("button", { class: "btn sg-btn", "aria-expanded": "false", onclick: e => {
      const open = e.currentTarget.getAttribute("aria-expanded") !== "true";
      e.currentTarget.setAttribute("aria-expanded", String(open));
      sessionStorage.setItem("sgOpen", open ? opt.pid : "");
      open ? renderSuggest(opt.pid, panel) : panel.replaceChildren(); } },
    `✦ New for this playlist (${sg.n})`));
  $("#main").replaceChildren(hero, panel, tt);
  if (sg && sessionStorage.getItem("sgOpen") === opt.pid) { actions.querySelector(".sg-btn").setAttribute("aria-expanded", "true"); renderSuggest(opt.pid, panel); }
}

// Sort (kept between visits) and era filter (per view) over the original release year.
const SORTS = { list: "List order", old: "Oldest first", new: "Newest first", title: "Title A–Z", artist: "Artist A–Z" };
function trackTable(allIds, contextName, opt = {}) {
  let sort = SORTS[localStorage.getItem("listSort")] ? localStorage.getItem("listSort") : "list", era = "", ids = allIds;
  const decade = id => { const y = origYear(S.tracks[id]); return y ? y.slice(0, 3) + "0" : ""; };
  const decades = [...new Set(allIds.map(decade).filter(Boolean))].sort();
  const yr = id => +origYear(S.tracks[id]) || null;
  function compute() {
    let v = era ? allIds.filter(id => decade(id) === era) : [...allIds];
    const by = (f, dir = 1) => (a, b) => { const x = f(a), y = f(b);
      if (x == null || x === "") return y == null || y === "" ? 0 : 1;   // unknown last
      if (y == null || y === "") return -1;
      return (x < y ? -1 : x > y ? 1 : 0) * dir; };
    const str = k => id => (S.tracks[id][k] || "").toLowerCase();
    if (sort === "old") v.sort((a, b) => by(yr)(a, b) || by(str(A))(a, b));
    else if (sort === "new") v.sort((a, b) => by(yr, -1)(a, b) || by(str(A))(a, b));
    else if (sort === "title") v.sort(by(str(T)));
    else if (sort === "artist") v.sort((a, b) => by(str(A))(a, b) || by(yr)(a, b));
    ids = v;
  }
  const tbody = h("tbody");
  const table = h("table", { class: "tracks" },
    h("thead", {}, h("tr", {}, h("th", { class: "num" }, "#"), h("th", { class: "thumb" }),
      h("th", {}, "Title"), h("th", { class: "album" }, "Album"),
      h("th", { class: "yr", title: "Year the song first came out (this copy's year below, when different)" }, "Year"),
      h("th", { class: "dur" }, "Time"), h("th", { class: "more" }))),
    tbody);
  let shown = 0;
  const sentinel = h("div", { class: "sentinel" });
  const label = () => contextName + (era ? ` · ${era}s` : "");
  function more() {
    const end = Math.min(ids.length, shown + 200);
    for (; shown < end; shown++) {
      const i = shown, id = ids[i], t = S.tracks[id];
      const play = () => playList(ids, i, label());
      const oy = t[OR]?.[0], y = copyYear(t);
      const tr = h("tr", { class: "row" + (cur() === id ? " playing" : ""), "data-id": id, tabindex: 0,
          onclick: e => { if (!e.target.closest(".more")) play(); },
          onkeydown: e => { if (e.key === "Enter" && !e.target.closest(".more")) play(); } },
        h("td", { class: "num" }, i + 1),
        h("td", { class: "thumb" }, coverImg(id)),
        h("td", {}, h("div", { class: "t-title" }, t[T]),
          h("div", { class: "t-artist" }, t[A], t[F] === "flac" ? h("span", { class: "badge flac", style: "margin-left:6px" }, "flac") : null)),
        h("td", { class: "album", title: t[AL] }, t[AL] || ""),
        h("td", { class: "yr", title: [yearText(t), yearTitle(t)].filter(Boolean).join("\n") },
          oy || y, oy ? h("div", { class: "yr-copy" }, `copy ${y}`) : null),
        h("td", { class: "dur" }, t[D] ? fmtTime(t[D]) : ""),
        h("td", { class: "more" }, h("button", { class: "icon-btn", "aria-label": "More actions",
          onclick: e => trackMenu(e, id, opt.userId, ids) }, "⋯")));
      tbody.append(tr);
    }
    if (shown >= ids.length) io.disconnect();
  }
  const io = new IntersectionObserver(es => es.some(e => e.isIntersecting) && more(), { root: $("#main"), rootMargin: "600px" });
  const empty = h("p", { class: "muted" });
  function render() {
    compute(); shown = 0; tbody.replaceChildren(); io.disconnect(); more();
    if (shown < ids.length) queueMicrotask(() => io.observe(sentinel));
    empty.textContent = ids.length ? "" : allIds.length ? "Nothing from that decade here." : "No tracks here yet.";
    count.textContent = era ? `${fmtNum(ids.length)} of ${fmtNum(allIds.length)}` : "";
  }
  const sel = (val, opts, on, aria) => h("select", { class: "tt-sel", "aria-label": aria, onchange: e => on(e.target.value) },
    opts.map(([v, l]) => h("option", { value: v, ...(v === val ? { selected: "" } : {}) }, l)));
  const count = h("span", { class: "muted small" });
  const bar = allIds.length > 1 && !opt.plain ? h("div", { class: "tt-bar" },
    sel(sort, Object.entries(SORTS), v => { sort = v; localStorage.setItem("listSort", v); render(); }, "Sort"),
    decades.length > 1 ? sel(era, [["", "All years"], ...decades.map(d => [d, d + "s"])], v => { era = v; render(); }, "Decade") : null,
    count) : null;
  const wrap = h("div", {}, bar, table, sentinel, empty);
  render();
  wrap.visible = () => ids; wrap.label = label;
  return wrap;
}

// ---------------------------------------------------------------- suggestions
// New music for big playlists: things logged nowhere in the library, found through MusicBrainz
// from tracks already in the playlist. Played through YouTube's own embedded player (nothing is
// downloaded); keep / "not this" are stored on the server.
const SG_KIND = { flip: "Other side", version: "Other version", members: "Shared members" };
async function renderSuggest(pid, panel, filter = "") {
  panel.replaceChildren(h("p", { class: "muted small" }, "Loading suggestions…"));
  let d;
  try { d = await api(`/api/suggest/${encodeURIComponent(pid)}`); }
  catch (e) { panel.replaceChildren(h("p", { class: "muted" }, "No suggestions yet: " + e.message)); return; }
  const verdict = async (key, v) => {
    try { await api(`/api/suggest/${encodeURIComponent(pid)}/feedback`, { method: "POST", body: JSON.stringify({ key, verdict: v }) }); }
    catch (e) { toast("Couldn't save: " + e.message); return; }
    if (S.suggest?.[pid]) { if (v === "no") S.suggest[pid].n--; }
    renderSuggest(pid, panel, filter);
  };
  const kinds = [...new Set(d.items.flatMap(i => i.kinds))];
  const items = filter ? d.items.filter(i => i.kinds.includes(filter)) : d.items;
  const stat = Object.entries(d.stats).map(([k, v]) => `${SG_KIND[k] || k}: kept ${v.keep}, not ${v.no}`).join(" · ");
  const row = i => h("li", { class: "sg-item" + (i.verdict === "keep" ? " kept" : "") },
    h("button", { class: "icon-btn sg-play", "aria-label": `Play ${i.artist} ${i.title || ""} from YouTube`,
      onclick: () => ytDock(`${i.artist} ${i.title || ""}`.trim(), `${i.title ? i.title + " — " : ""}${i.artist}`) }, "▶"),
    h("div", { class: "sg-main" },
      h("div", {}, h("strong", {}, i.title || i.artist), i.title ? h("span", { class: "muted" }, " · " + i.artist) : null,
        i.year ? h("span", { class: "muted" }, " · " + i.year) : null,
        ...i.kinds.map(k => h("span", { class: "sg-kind" }, SG_KIND[k] || k))),
      h("div", { class: "small muted" }, i.reasons.join("; "),
        i.passed_over ? h("span", { class: "sg-warn" }, ` · you've heard this artist ${i.passed_over}× in index-only playlists and kept none`) : null)),
    i.verdict === "keep"
      ? h("button", { class: "btn small", onclick: () => verdict(i.key, "clear") }, "Kept ✓")
      : h("button", { class: "btn small", onclick: () => verdict(i.key, "keep") }, "Keep"),
    h("button", { class: "btn small ghost", onclick: () => verdict(i.key, "no") }, "Not this"));
  const keptText = d.kept.map(k => `${k.artist}${k.title ? " - " + k.title : ""}`).join("\n");
  panel.replaceChildren(h("div", { class: "sg" },
    h("div", { class: "sg-head" },
      h("div", {}, h("h2", { class: "section-title" }, "New for this playlist"),
        h("p", { class: "muted small" }, `Found on MusicBrainz from ${d.seeds} matched tracks here; nothing listed is anywhere in your library or index-only playlists. ` +
          "▶ plays it from YouTube without downloading. Keep builds a list to add to the YouTube playlist yourself.")),
      kinds.length > 1 ? h("div", { class: "chips" },
        [["", "All"], ...kinds.map(k => [k, SG_KIND[k] || k])].map(([k, l]) =>
          h("button", { class: "chip" + (k === filter ? " on" : ""), onclick: () => renderSuggest(pid, panel, k) }, l))) : null),
    items.length ? h("ol", { class: "sg-list" }, items.map(row))
      : h("p", { class: "muted" }, "Nothing here yet. The finder works through MusicBrainz slowly; more arrive as it goes."),
    stat ? h("p", { class: "muted small" }, "Your verdicts so far: " + stat) : null,
    d.kept.length ? h("details", { class: "sg-kept" }, h("summary", {}, `Kept (${d.kept.length})`),
      h("ul", {}, d.kept.map(k => h("li", {}, `${k.artist}${k.title ? " – " + k.title : ""}`,
        k.yt ? [" · ", ext(`https://www.youtube.com/watch?v=${k.yt}`, "YouTube")] : null))),
      h("button", { class: "btn small", onclick: () => navigator.clipboard.writeText(keptText).then(() => toast("Copied")) }, "Copy list")) : null));
}
async function ytDock(q, label) {
  let dock = $("#yt-dock");
  if (!dock) { dock = h("div", { id: "yt-dock", role: "dialog", "aria-label": "YouTube player" }); document.body.append(dock); }
  dock.replaceChildren(h("div", { class: "yt-bar" }, h("span", {}, "Finding on YouTube…"),
    h("button", { class: "icon-btn", "aria-label": "Close", onclick: () => dock.remove() }, "✕")));
  let r;
  try { r = await api(`/api/suggest-yt?q=${encodeURIComponent(q)}`); }
  catch (e) { dock.querySelector("span").textContent = "YouTube search failed: " + e.message; return; }
  if (!r.id) { dock.querySelector("span").textContent = "Not found on YouTube."; return; }
  if (!audio.paused) audio.pause();
  dock.replaceChildren(
    h("div", { class: "yt-bar" }, h("span", { title: label }, label),
      ext(`https://www.youtube.com/watch?v=${r.id}`, "YouTube ↗"),
      h("button", { class: "icon-btn", "aria-label": "Close", onclick: () => dock.remove() }, "✕")),
    h("iframe", { src: `https://www.youtube-nocookie.com/embed/${r.id}?autoplay=1&rel=0`, title: label,
      allow: "autoplay; encrypted-media; picture-in-picture", referrerpolicy: "strict-origin-when-cross-origin", allowfullscreen: "" }));
}

// ---------------------------------------------------------------- search
let searchTimer;
$("#search").addEventListener("input", e => {
  clearTimeout(searchTimer);
  const q = e.target.value.trim();
  searchTimer = setTimeout(() => {
    const url = q ? `#/search/${encodeURIComponent(q)}` : "#/all";
    if (url === location.hash) return;
    // one history entry per search, not per keystroke; hashchange doesn't fire for these
    if (location.hash.startsWith("#/search/")) history.replaceState(null, "", url);
    else history.pushState(null, "", url);
    route();
  }, 200);
});
function viewSearch(q) {
  if (document.activeElement !== $("#search") && $("#search").value.trim() !== q) $("#search").value = q;
  const terms = norm(q).split(/\s+/).filter(Boolean);
  const ids = terms.length ? S.searchIndex.filter(([, s]) => terms.every(t => s.includes(t))).map(([id]) => id) : [];
  const pls = terms.length ? [...S.playlists.map(p => ({ href: `#/p/${p.id}`, name: p.title })),
    ...Object.entries(S.user).map(([id, p]) => ({ href: `#/u/${id}`, name: p.name }))]
    .filter(p => terms.every(t => norm(p.name).includes(t))) : [];
  const tt = trackTable(ids, `Search: ${q}`);
  const kids = [h("div", { class: "hero" }, h("div", {}, h("div", { class: "kind" }, "Search"),
    h("h1", {}, `“${q}”`), h("div", { class: "muted" }, `${fmtNum(ids.length)} tracks`),
    ids.length ? h("div", { class: "actions" },
      h("button", { class: "btn primary", onclick: () => playList(tt.visible(), 0, tt.label(), "shuffle") }, "▶ Shuffle results")) : null))];
  if (pls.length) kids.push(h("h2", { class: "section-title" }, "Playlists"),
    h("div", { class: "chips" }, pls.map(p => h("a", { class: "chip", href: p.href }, p.name))));
  kids.push(tt);
  $("#main").replaceChildren(...kids);
}

// ---------------------------------------------------------------- remember where we left off
// Queue, position in it, the place in the current track and the page are kept in localStorage,
// so a refresh or reopening the site comes back to the same spot (paused: browsers don't allow
// audio to start on its own after a reload).
let lastSave = 0;
function saveSession() {
  if (!cur() || S.restoring) return;
  lastSave = Date.now();
  const t = S.resumeAt && S.resumeAt.id === cur() && !audio.src ? S.resumeAt.t : audio.currentTime || 0;
  try {
    localStorage.setItem("session", JSON.stringify({ v: 1, queue: S.queue, qi: S.qi, context: S.context,
      contextName: S.contextName, mode: S.mode || null, t: Math.floor(t), saved: Date.now() }));
  } catch { /* storage full or disabled: nothing to do */ }
}
function restoreSession() {
  let st;
  try { st = JSON.parse(localStorage.getItem("session") || "null"); } catch { return; }
  if (!st || st.v !== 1 || !Array.isArray(st.queue)) return;
  const id = st.queue[st.qi];
  if (!id || !S.tracks[id]) return;                       // track gone from the library
  const keep = x => S.tracks[x];
  const before = st.queue.slice(0, st.qi).filter(keep), after = st.queue.slice(st.qi + 1).filter(keep);
  S.queue = [...before, id, ...after]; S.qi = before.length;
  S.context = (st.context || []).filter(keep); S.contextName = st.contextName || ""; S.mode = st.mode || null;
  S.resumeAt = { id, t: st.t || 0 };
  updateNowPlaying(id);
  const d = S.tracks[id][D] || 0;
  $("#seek").value = d ? (S.resumeAt.t / d) * 1000 : 0;
  $("#t-cur").textContent = fmtTime(S.resumeAt.t); $("#t-dur").textContent = fmtTime(d);
  setPlayIcon();
  if (S.resumeAt.t > 5 || S.qi > 0) toast(`Back where you left off: “${S.tracks[id][T]}” at ${fmtTime(S.resumeAt.t)} · press play`);
}
addEventListener("pagehide", saveSession);
document.addEventListener("visibilitychange", () => { if (document.hidden) saveSession(); });
addEventListener("hashchange", () => localStorage.setItem("lastView", location.hash));

// ---------------------------------------------------------------- playback
const cur = () => S.queue[S.qi];
// mode: "shuffle" = shuffled from a random track, "ordered" = in list order from `start`
// (both only for this list, the shuffle toggle is left alone); null = follow the toggle.
function playList(ids, start = 0, name = "", mode = null) {
  if (!ids.length) return;
  S.context = ids.slice(); S.contextName = name; S.mode = mode;
  const first = mode === "shuffle" ? ids[Math.floor(Math.random() * ids.length)] : ids[start];
  buildQueue(first);
  playIndex(0);
  saveSession();
}
const shuffling = () => S.mode ? S.mode === "shuffle" : S.shuffle;
function buildQueue(firstId) {
  if (shuffling()) S.queue = [firstId, ...shuffled(S.context.filter(id => id !== firstId))];
  else { const i = S.context.indexOf(firstId); S.queue = S.context.slice(i); }
  S.qi = 0;
}
function setShuffle(on) {
  S.shuffle = on; S.mode = null; localStorage.setItem("shuffle", on ? "1" : "0");
  $("#btn-shuffle").setAttribute("aria-pressed", String(on));
  if (cur()) { const id = cur(); const played = S.queue.slice(0, S.qi);
    buildQueue(id); S.queue = [...played, ...S.queue]; S.qi = played.length; }
}
async function streamUrl(id) {
  const c = S.urlCache[id];
  if (c && c.exp > Date.now() + 60000) return c.url;
  const r = await api(`/api/stream/${encodeURIComponent(id)}`);
  S.urlCache[id] = { url: r.url, exp: Date.now() + r.ttl * 1000 };
  return r.url;
}
let playToken = 0;
async function playIndex(i, retried = false) {
  if (i < 0 || i >= S.queue.length) return;
  S.qi = i; const id = cur(), t = S.tracks[id], token = ++playToken;
  if (S.resumeAt && S.resumeAt.id !== id) S.resumeAt = null;
  if (!retried) updateNowPlaying(id);
  try {
    const url = await streamUrl(id);
    if (token !== playToken) return;
    audio.src = url;
    if (S.resumeAt && S.resumeAt.id === id) audio.currentTime = S.resumeAt.t;   // start where we left off
    S.resumeAt = null;
    await audio.play();
  } catch (err) {
    if (token !== playToken) return;
    if (err.name === "NotAllowedError") { setPlayIcon(); return; }
    // the file may have just been replaced (e.g. opus -> flac upgrade): fresh link, one retry
    if (!retried) { delete S.urlCache[id]; return playIndex(i, true); }
    toast(`Can't play “${t[T]}”, skipping`); console.warn(err);
    setTimeout(() => token === playToken && next(), 800);
  }
  prefetch();
}
function prefetch() { const n = S.queue[S.qi + 1]; if (n) streamUrl(n).catch(() => {}); }
function next() { if (S.qi + 1 < S.queue.length) playIndex(S.qi + 1);
  else if (S.context.length && shuffling()) { buildQueue(S.context[Math.floor(Math.random() * S.context.length)]); playIndex(0); } }
function prev() { if (audio.currentTime > 4) audio.currentTime = 0; else playIndex(Math.max(0, S.qi - 1)); }
function togglePlay() { if (!audio.src) { if (S.context.length) playIndex(S.qi); return; }
  audio.paused ? audio.play() : audio.pause(); }
function playNext(id) {
  if (!cur()) { S.context = [id]; S.queue = [id]; playIndex(0); return; }
  S.queue.splice(S.qi + 1, 0, id); toast("Playing next");
}
function addToQueue(id) { if (!cur()) return playNext(id); S.queue.push(id); toast("Added to queue"); }

function updateNowPlaying(id) {
  const t = S.tracks[id];
  $("#np-title").textContent = t[T];
  $("#np-artist").replaceChildren(h("a", { href: `#/search/${encodeURIComponent(firstArtist(t[A]))}` }, t[A] || ""));
  $("#np-album").textContent = [t[AL], yearText(t)].filter(Boolean).join(" · ");
  $("#np-album").title = yearTitle(t);
  const img = $("#np-cover");
  if (t[C]) { img.src = coverUrl(id); img.hidden = false; $("#np-art-ph").hidden = true; }
  else { img.hidden = true; $("#np-art-ph").hidden = false; }
  renderAlbumPanel(id);
  const b = $("#np-format"); b.hidden = !t[F]; b.textContent = t[F] || ""; b.className = "badge " + (t[F] || "");
  const q = qualityText(t), qe = $("#np-quality");
  qe.textContent = q.text; qe.title = q.title; qe.className = "np-quality " + (t[F] === "flac" ? "lossless" : "lossy") + (q.clipped ? " clipped" : "");
  applyInks(t);
  $("#liner").hidden = false;
  if ($("#liner").open) loadLiner(id);
  document.title = `${t[T]} · ${t[A]}`;
  document.querySelectorAll("tr.row").forEach(r => r.classList.toggle("playing", r.dataset.id === id));
  if ("mediaSession" in navigator) {
    navigator.mediaSession.metadata = new MediaMetadata({ title: t[T], artist: t[A], album: t[AL] || "",
      artwork: t[C] ? [{ src: coverUrl(id), sizes: "600x600", type: "image/jpeg" }] : [] });
  }
}
function setPlayIcon() { const p = !audio.paused; $("#btn-play").textContent = p ? "⏸" : "▶";
  $("#btn-play").setAttribute("aria-label", p ? "Pause" : "Play"); }
audio.addEventListener("play", setPlayIcon);
audio.addEventListener("pause", setPlayIcon);
audio.addEventListener("ended", next);
audio.addEventListener("pause", saveSession);
audio.addEventListener("error", () => { if (audio.src && cur()) { delete S.urlCache[cur()];
  toast("Playback error, skipping"); setTimeout(next, 800); } });
let seeking = false;
audio.addEventListener("timeupdate", () => {
  if (seeking) return;
  const d = audio.duration || S.tracks[cur()]?.[D] || 0;
  $("#seek").value = d ? (audio.currentTime / d) * 1000 : 0;
  $("#t-cur").textContent = fmtTime(audio.currentTime); $("#t-dur").textContent = fmtTime(d);
  if (Date.now() - lastSave > 5000) saveSession();
});
$("#seek").addEventListener("input", () => { seeking = true;
  const d = audio.duration || 0; $("#t-cur").textContent = fmtTime($("#seek").value / 1000 * d); });
$("#seek").addEventListener("change", () => { const d = audio.duration || 0;
  if (d) audio.currentTime = $("#seek").value / 1000 * d;
  else if (S.resumeAt && cur()) { S.resumeAt.t = $("#seek").value / 1000 * (S.tracks[cur()][D] || 0); saveSession(); }
  seeking = false; });
$("#volume").value = localStorage.getItem("volume") ?? 90;
audio.volume = $("#volume").value / 100;
$("#volume").addEventListener("input", e => { audio.volume = e.target.value / 100; localStorage.setItem("volume", e.target.value); });
$("#btn-play").addEventListener("click", togglePlay);
$("#btn-next").addEventListener("click", next);
$("#btn-prev").addEventListener("click", prev);
$("#btn-shuffle").addEventListener("click", () => { setShuffle(!S.shuffle); toast(S.shuffle ? "Shuffle on" : "Shuffle off"); });
$("#btn-shuffle").setAttribute("aria-pressed", String(S.shuffle));
$("#btn-queue").addEventListener("click", viewQueue);
if ("mediaSession" in navigator) {
  navigator.mediaSession.setActionHandler("play", () => audio.src ? audio.play() : togglePlay());
  navigator.mediaSession.setActionHandler("pause", () => audio.pause());
  navigator.mediaSession.setActionHandler("nexttrack", next);
  navigator.mediaSession.setActionHandler("previoustrack", prev);
}
document.addEventListener("keydown", e => {
  if (e.target.matches("input, textarea") || e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.code === "Space") { e.preventDefault(); togglePlay(); }
  else if (e.key === "n") next(); else if (e.key === "p") prev();
  else if (e.key === "s") $("#btn-shuffle").click();
  else if (e.key === "/") { e.preventDefault(); setLibrary(true); $("#search").focus(); }
});

function viewQueue() { if (location.hash === "#/queue") renderQueue(); else location.hash = "#/queue"; }
function renderQueue() {
  const up = S.queue.slice(S.qi);
  $("#main").replaceChildren(h("div", { class: "hero" }, h("div", {}, h("div", { class: "kind" }, "Queue"),
    h("h1", {}, S.contextName || "Queue"),
    h("div", { class: "muted" }, `${fmtNum(up.length)} tracks up next${shuffling() ? " · shuffled" : ""}`))),
    trackTable(up, S.contextName, { plain: true }));
}

// ---------------------------------------------------------------- status (worker)
const PHASES = {
  index: ["Index", "Reading your sources (YouTube, Spotify, uploads)"],
  download: ["Download", "Fetching audio from YouTube"],
  suggest: ["Suggestions", "New music for the big playlists (MusicBrainz)"],
  tag: ["Tag", "MusicBrainz details & covers"],
  upgrade: ["Soulseek", "FLAC search through slskd"],
  archive: ["Internet Archive", "Lossless copies of old recordings"],
  ingest: ["Ingest", "FLACs dropped in the bucket's inbox"],
  build: ["Build", "Library folders & catalogue"],
  upload: ["Upload", "Sync to S3 / the site"],
};
const fmtDur = s => { if (s == null) return ""; s = Math.round(s);
  const d = Math.floor(s / 86400), hh = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return d ? `${d}d ${hh}h` : hh ? `${hh}h ${m}m` : m ? `${m}m` : `${s}s`; };
const ago = t => t ? `${fmtDur(Date.now() / 1000 - t)} ago` : "";
function bar(done, total) {
  const pct = total ? Math.min(100, done / total * 100) : 0;
  return h("div", { class: "pbar", role: "progressbar", "aria-valuenow": Math.round(pct), "aria-valuemin": 0, "aria-valuemax": 100 },
    h("div", { style: `width:${pct}%` }));
}
let statusTimer;
async function syncNow() {
  try { await api("/api/sync", { method: "POST" }); toast("Sync requested: the worker starts within a few seconds"); }
  catch (e) { toast(e.message); }
}

// ---------------------------------------------------------------- sources
const MODE_LABEL = { auto: "Auto", folder: "Own folder", index_only: "Index only", skip: "Skip" };
function srcLabel(u) {
  if (u === "spotify:me") return "Spotify · all my playlists";
  if (u === "spotify:liked") return "Spotify · Liked Songs";
  if (u.startsWith("upload:")) return "Upload · " + u.slice(7);
  if (/spotify/.test(u)) return "Spotify playlist · " + u.replace(/^https?:\/\//, "");
  return "YouTube · " + u.replace(/^https?:\/\/(www\.)?/, "");
}
function modeSelect(value, modes, onchange) {
  return h("select", { class: "tt-sel", onchange: e => onchange(e.target.value) },
    modes.map(m => h("option", { value: m, selected: m === value ? "" : null }, MODE_LABEL[m])));
}
async function viewSources() {
  const body = h("div", { class: "sources" }, h("p", { class: "muted" }, "Loading…"));
  $("#main").replaceChildren(h("div", { class: "hero" }, h("div", {},
    h("div", { class: "kind" }, "Library"), h("h1", {}, "Sources"),
    h("div", { class: "muted" }, "Where playlists come from. Saved with the library, so they survive a move.")),
    h("button", { class: "btn", onclick: syncNow }, "Sync now")), body);
  let d;
  try { d = await api("/api/sources"); } catch (e) { return body.replaceChildren(h("p", { class: "muted" }, e.message)); }
  const reload = () => viewSources();
  const call = async (url, opt, ok) => { try { const r = await api(url, opt); if (ok) toast(typeof ok === "function" ? ok(r) : ok); reload(); } catch (e) { toast(e.message); } };
  const json = (method, obj) => ({ method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(obj) });

  // add
  const url = h("input", { class: "search-in", placeholder: "YouTube channel or playlist link, or a Spotify playlist link", style: "flex:1" });
  let mode = "auto";
  const add = h("form", { class: "src-add", onsubmit: e => { e.preventDefault();
      call("/api/sources", json("POST", { url: url.value, mode }), "Added: indexing starts now"); } },
    url, modeSelect(mode, ["auto", "folder", "index_only"], v => mode = v), h("button", { class: "btn" }, "Add"));
  const sp = d.spotify;
  const quick = h("div", { class: "row gap" },
    h("button", { class: "btn ghost small", disabled: sp.connected ? null : "", onclick: () => call("/api/sources", json("POST", { url: "spotify:me" }), "Added") }, "+ Spotify: all my playlists"),
    h("button", { class: "btn ghost small", disabled: sp.connected ? null : "", onclick: () => call("/api/sources", json("POST", { url: "spotify:liked" }), "Added") }, "+ Spotify: Liked Songs"));

  // spotify account
  const paste = h("input", { class: "search-in", placeholder: "Paste the address your browser ended up at (http://127.0.0.1…)", style: "flex:1" });
  const finish = h("form", { class: "src-add", hidden: "", onsubmit: e => { e.preventDefault();
      call("/api/spotify/finish", json("POST", { url: paste.value }), r => `Connected as ${r.name}`); } },
    paste, h("button", { class: "btn" }, "Finish"));
  const spCard = h("div", { class: "src-card" }, h("div", { class: "row-between" },
    h("div", {}, h("b", {}, "Spotify account"), h("div", { class: "muted small" },
      !sp.configured ? "Not set up: add SPOTIFY_CLIENT_ID to .env (README → Spotify), or upload your Spotify data export below."
      : sp.connected ? "Connected. Playlists and Liked Songs are indexed; audio is matched on YouTube."
      : "Ready to connect.")),
    sp.configured ? (sp.connected
      ? h("button", { class: "btn ghost small", onclick: () => call("/api/spotify", { method: "DELETE" }, "Disconnected") }, "Disconnect")
      : h("button", { class: "btn small", onclick: async () => {
          try { const r = await api("/api/spotify/login", { method: "POST" }); window.open(r.url, "_blank", "noopener");
            if (!/^https:/.test(r.redirect_uri)) finish.hidden = false; } catch (e) { toast(e.message); } } }, "Connect Spotify")) : ""),
    finish);

  // upload
  const file = h("input", { type: "file", accept: ".zip,.csv,.json", hidden: "", onchange: async e => {
    const f = e.target.files[0]; if (!f) return;
    toast(`Uploading ${f.name}…`);
    try {
      const r = await fetch(`/api/sources/upload?name=${encodeURIComponent(f.name)}`, { method: "POST", body: f });
      const j = await r.json(); if (!r.ok) throw new Error(j.detail || r.statusText);
      toast(`${f.name}: ${fmtNum(j.playlists)} playlists, ${fmtNum(j.tracks)} tracks`); reload();
    } catch (err) { toast(err.message); }
  } });
  const up = h("div", { class: "src-card" }, h("div", { class: "row-between" },
    h("div", {}, h("b", {}, "Upload a file"), h("div", { class: "muted small" },
      "Your Spotify data export (spotify.com → Account → Privacy → Download your data, the .zip) or a CSV from Exportify and similar. No developer account needed.")),
    h("button", { class: "btn small", onclick: () => file.click() }, "Choose file…")), file);

  // list
  const list = d.sources.length ? d.sources.map(s => h("div", { class: "src-card" },
    h("div", { class: "row-between" },
      h("div", {}, h("b", {}, /[?&]list=/.test(s.url) && s.playlists.length === 1
          ? ["YouTube playlist · ", ext(s.url, s.playlists[0].title)] : srcLabel(s.url)),
        h("div", { class: "muted small" }, `${fmtNum(s.playlists.length)} playlist${s.playlists.length === 1 ? "" : "s"} · ${fmtNum(s.playlists.reduce((n, p) => n + p.tracks, 0))} tracks`),
        s.error ? h("div", { class: "alert warn small" }, s.error) : null),
      h("div", { class: "row gap" },
        modeSelect(s.mode || "auto", ["auto", "folder", "index_only"], v => call(`/api/sources/${s.id}`, json("PATCH", { mode: v }))),
        h("button", { class: "btn ghost small", onclick: () => confirm(`Remove ${srcLabel(s.url)}? Its playlists leave the library on the next sync.`) &&
          call(`/api/sources/${s.id}`, { method: "DELETE" }, "Removed") }, "Remove"))),
    s.playlists.length ? h("details", {}, h("summary", { class: "muted small" }, "Playlists"),
      h("table", { class: "steps" }, s.playlists.map(p => h("tr", {},
        h("td", {}, p.kind === "themed" ? h("a", { href: `#/p/${p.id}` }, p.title) : p.title),
        h("td", { class: "muted" }, `${fmtNum(p.tracks)}` + (p.unmatched ? ` (+${fmtNum(p.unmatched)} not found on YouTube)` : "")),
        h("td", { class: "muted" }, p.kind === "themed" ? "own folder" : "index only"),
        h("td", {}, modeSelect(p.override, ["auto", "folder", "index_only", "skip"], v => call(`/api/playlist-mode/${p.id}`, json("PUT", { mode: v }), "Saved: applies on the next sync"))))))) : null))
    : [h("p", { class: "muted" }, "No sources yet. Add one above.")];
  const skipped = d.skipped.length ? h("p", { class: "muted small" }, `${d.skipped.length} playlist(s) skipped.`,
    " ", h("a", { href: "#", onclick: e => { e.preventDefault(); Promise.all(d.skipped.map(pid => api(`/api/playlist-mode/${pid}`, json("PUT", { mode: "auto" })))).then(reload); } }, "Bring them back")) : null;
  body.replaceChildren(add, quick,
    h("p", { class: "muted small" }, "Own folder: downloaded into a folder of its own. Index only: music you've already heard; kept in the index (so suggestions skip it) but not downloaded. Auto: own folder unless the title matches INDEX_ONLY_PATTERNS."),
    h("h2", { class: "section-title" }, "Your sources"), ...list, skipped || "",
    h("h2", { class: "section-title" }, "Connect & import"), spCard, up);
}
function viewStatus() {
  const body = h("div", { class: "status" }, h("p", { class: "muted" }, "Loading…"));
  const stamp = h("span", {});
  $("#main").replaceChildren(h("div", { class: "hero" }, h("div", {},
    h("div", { class: "kind" }, "Server"), h("h1", {}, "Status"),
    h("div", { class: "muted" }, "What the worker is doing · live ", stamp)),
    h("button", { class: "btn", onclick: syncNow }, "Sync now")), body);
  clearInterval(statusTimer);
  const load = async () => {
    if (!location.hash.startsWith("#/status")) return clearInterval(statusTimer);
    if (document.hidden) return;
    try {
      const r = await fetch("/api/dashboard", { cache: "no-store" });
      if (r.status === 401) return location.reload();
      renderStatus(body, await r.json());
      stamp.textContent = `· updated ${new Date().toLocaleTimeString()}`;
    } catch { stamp.textContent = "· connection lost, retrying"; }
  };
  load(); statusTimer = setInterval(load, 3000);
}
function renderStatus(el, d) {
  if (d.error) return el.replaceChildren(h("p", { class: "muted" }, d.error));
  const L = d.library || {}, site = d.site || {};
  const cards = h("div", { class: "cards" },
    card(`${fmtNum(L.themed_downloaded || 0)} / ${fmtNum(L.themed_tracks || 0)}`, "folder tracks downloaded"),
    card(fmtNum(site.tracks || 0), "tracks on the site", site.built ? `built ${ago(Date.parse(site.built) / 1000)}` : ""),
    card(fmtNum(L.flac || 0), "lossless (FLAC)"),
    card(fmtBytes(L.cached_bytes || 0), "downloaded audio on the server"),
    card(fmtNum(L.failed_permanent || 0), "unavailable on YouTube", `${fmtNum((L.failed || 0) - (L.failed_permanent || 0))} to retry`));
  const overall = h("div", { class: "overall" },
    h("div", { class: "row-between" }, h("span", {}, "All playlists, including index-only ones (not downloaded)"),
      h("span", { class: "muted" }, `${fmtNum(L.downloaded || 0)} / ${fmtNum(L.tracks || 0)}`)),
    bar(L.downloaded || 0, L.tracks || 0),
    h("div", { class: "row-between" }, h("span", {}, "Folder playlists"),
      h("span", { class: "muted" }, `${((L.themed_downloaded || 0) / (L.themed_tracks || 1) * 100).toFixed(1)} %`)),
    bar(L.themed_downloaded || 0, L.themed_tracks || 0));
  const phases = h("div", { class: "phases" }, d.phases.map(p => {
    const [name, desc] = PHASES[p.phase] || [p.phase, ""];
    const running = p.state === "running", big = p.total > 1;
    const cool = running && /cooling down/i.test(p.current || "");
    const stats = Object.entries(p.stats || {}).filter(([, v]) => v).map(([k, v]) =>
      h("span", { class: "stat" + (/fail|suspect/.test(k) ? " warn" : /ok|found|matched/.test(k) && !/not|un/.test(k) ? " good" : "") },
        `${fmtNum(v)} ${k.replace("_", " ")}`));
    return h("div", { class: "phase " + p.state + (cool ? " cooling" : "") },
      h("div", { class: "phase-head" },
        h("div", {}, h("div", { class: "phase-name" }, name), h("div", { class: "muted small" }, desc)),
        h("span", { class: "pill " + (cool ? "cooling" : p.state) },
          cool ? "paused" : running ? "running" : p.state === "done" ? `done ${ago(p.updated)}` : `stopped ${ago(p.updated)}`)),
      big ? bar(p.done, p.total) : null,
      big ? h("div", { class: "row-between small" },
        h("span", {}, `${fmtNum(p.done)} / ${fmtNum(p.total)}`),
        h("span", { class: "muted" }, running && p.per_min && !cool
          ? `${p.per_min.toFixed(1)}/min · about ${fmtDur(p.eta)} left` : "")) : null,
      p.current ? h("div", { class: "phase-now" + (cool ? " cooling" : "") },
        cool ? "⏸ " + p.current.replace(/^YouTube bot check: /, "YouTube asked to slow down: ") : "▸ " + p.current) : null,
      stats.length ? h("div", { class: "stats" }, h("span", { class: "muted small" }, "this run:"), stats) : null);
  }));
  const log = h("details", { class: "log" }, h("summary", {}, "Recent log"),
    h("pre", {}, (d.log || []).join("\n")));
  const alerts = (d.alerts || []).length ? h("div", { class: "alerts" }, d.alerts.map(a =>
    h("div", { class: "alert " + (a.level || "warn") }, a.text, h("span", { class: "muted small" }, ` · since ${ago(a.since)}`)))) : null;
  const W = d.worker || {}, steps = Object.entries(W.steps || {});
  const health = steps.length ? h("details", { class: "log" }, h("summary", {},
      W.next_cycle ? `Worker: next sync in ${fmtDur(Math.max(0, W.next_cycle - Date.now() / 1000))}` : "Worker"),
    h("table", { class: "steps" }, steps.map(([k, v]) => h("tr", {},
      h("td", {}, k), h("td", { class: v.fails ? "warn" : "good" }, v.fails ? `failing (${v.fails}×)` : "ok"),
      h("td", { class: "muted" }, v.last_ok ? `last ok ${ago(v.last_ok)}` : "never ok"),
      h("td", { class: "muted" }, v.secs != null ? fmtDur(v.secs) : ""))))) : null;
  el.replaceChildren(alerts || "", cards, h("h2", { class: "section-title" }, "Progress"), overall,
    h("h2", { class: "section-title" }, "Steps"), phases, health || "",
    log);
  if (log.dataset.open === "1") log.open = true;
}
function card(big, label, sub = "") {
  return h("div", { class: "card" }, h("div", { class: "v" }, big), h("div", { class: "k" }, label),
    sub ? h("div", { class: "k" }, sub) : null);
}

// ---------------------------------------------------------------- audio quality
const QY = 8;
function qualityText(t) {
  const q = t[QY] || {}, codec = (q.codec || t[F] || "").toUpperCase();
  const khz = q.rate ? `${(q.rate / 1000).toFixed(q.rate % 1000 ? 1 : 0)} kHz` : "";
  const parts = t[F] === "flac"
    ? [codec, q.bits ? `${q.bits}-bit` : "", khz, q.kbps ? `${q.kbps} kbps` : ""]
    : [codec, q.kbps ? `~${q.kbps} kbps` : "", khz];
  if (q.clipped) parts.push("clipped rip");
  const text = parts.filter(Boolean).join(" · ");
  let title = t[F] === "flac"
    ? "Lossless (FLAC upgrade from Soulseek or the Internet Archive)"
    : "Lossy, as downloaded from YouTube (no re-encoding)";
  if (q.clipped) title += `\nClipped: ${q.clip}‰ of samples sit at full scale (peak ${q.peak > 0 ? "+" : ""}${q.peak} dB). ` +
    "Someone boosted this upload until it flattened; it's at the top of the FLAC wish list.";
  return { text, title, clipped: !!q.clipped };
}

// ---------------------------------------------------------------- album panel
// Albums come from the tags (MusicBrainz match or YouTube Music metadata), not the playlists.
const firstArtist = a => (a || "").split(/,| & | feat\.? | ft\.? /i)[0].trim();
const albumKey = t => t[AL] ? `${norm(t[AL])}|${norm(firstArtist(t[A]))}` : null;
const TN = 7;   // disc*1000 + track number from MusicBrainz (0 = unknown)
function buildAlbumIndex() {
  S.albums = {}; S.byArtist = {};
  for (const [id, t] of Object.entries(S.tracks)) {
    const k = albumKey(t);
    if (k) (S.albums[k] ||= []).push(id);
    const a = norm(firstArtist(t[A]));
    if (a) (S.byArtist[a] ||= []).push(id);
  }
  const byTitle = (x, y) => (S.tracks[x][T] || "").localeCompare(S.tracks[y][T] || "");
  const byTrack = (x, y) => ((S.tracks[x][TN] || 1e6) - (S.tracks[y][TN] || 1e6)) || byTitle(x, y);
  Object.values(S.albums).forEach(l => l.sort(byTrack));
  Object.values(S.byArtist).forEach(l => l.sort(byTitle));
}
let albumShown = "";
// scroll only the album list itself (scrollIntoView would also shift the page sideways)
function keepInView(list) {
  const li = list.querySelector("li.cur");
  if (!li) return;
  const top = li.offsetTop, bottom = top + li.offsetHeight;   // list is the offsetParent
  if (top < list.scrollTop) list.scrollTop = top;
  else if (bottom > list.scrollTop + list.clientHeight) list.scrollTop = bottom - list.clientHeight;
}
function renderAlbumPanel(id) {
  const t = S.tracks[id], k = albumKey(t);
  let ids = k ? S.albums[k] || [id] : [], label;
  if (ids.length > 1) label = `From the album · ${t[AL]}`;
  else {
    ids = S.byArtist[norm(firstArtist(t[A]))] || [id];
    label = ids.length > 1 ? `More by ${firstArtist(t[A])}` : (t[AL] ? `From the album · ${t[AL]}` : "Album");
  }
  $("#album-label").textContent = label; $("#album-label").title = label;
  const list = $("#album-list");
  const sig = label + "|" + ids.join(",");
  if (sig === albumShown) {           // same list: only move the highlight
    list.querySelectorAll("li").forEach(li => li.classList.toggle("cur", li.dataset.id === id));
    keepInView(list);
    return;
  }
  albumShown = sig;
  const btn = $("#album-play"); btn.hidden = ids.length < 2;
  btn.onclick = () => playList(ids, 0, label, "ordered");
  list.replaceChildren(...ids.map((x, i) => h("li", { class: x === id ? "cur" : "", title: S.tracks[x][T],
      "data-id": x, tabindex: 0, onkeydown: e => e.key === "Enter" && playList(ids, i, label, "ordered"),
      onclick: () => playList(ids, i, label, "ordered") },
    h("span", { class: "al-t" }, S.tracks[x][TN] ? `${S.tracks[x][TN] % 1000}. ` : "", S.tracks[x][T]),
    h("span", { class: "al-d" }, S.tracks[x][D] ? fmtTime(S.tracks[x][D]) : ""))));
  if (ids.length < 2) list.append(h("li", { class: "empty" },
    "No other tracks from this album in the library yet."));
  list.scrollTop = 0;
  keepInView(list);
}

// ---------------------------------------------------------------- library panel toggle
function setLibrary(open) {
  $("#app").classList.toggle("lib-collapsed", !open);
  const b = $("#toggle-lib");
  b.setAttribute("aria-expanded", String(open));
  b.textContent = open ? "‹" : "›";               // collapse = arrow pointing in, towards the player
  b.title = open ? "Collapse library" : "Show library (playlists, search)";
  b.setAttribute("aria-label", b.title);
  localStorage.setItem("library", open ? "1" : "0");
}
$("#toggle-lib").addEventListener("click", () => setLibrary($("#app").classList.contains("lib-collapsed")));
// default: open on wide screens, closed on phones/tablets (where it floats over the content)
setLibrary(localStorage.getItem("library") === null ? innerWidth > 1000 : localStorage.getItem("library") === "1");
// on narrow screens the library floats: close it after picking something
document.addEventListener("click", e => {
  if (innerWidth <= 1000 && e.target.closest("#library a.nav-item")) setLibrary(false);
});

// ---------------------------------------------------------------- menus + user playlists
function closeMenu() { $("#menu").hidden = true; }
document.addEventListener("click", e => { if (!e.target.closest("#menu") && !e.target.closest(".more")) closeMenu(); });
document.addEventListener("keydown", e => { if (e.key === "Escape") closeMenu(); });
function openMenu(e, items) {
  const m = $("#menu"); m.replaceChildren(...items); m.hidden = false;
  const r = e.currentTarget.getBoundingClientRect();
  m.style.left = Math.min(r.right - m.offsetWidth, innerWidth - m.offsetWidth - 8) + "px";
  m.style.top = (r.bottom + m.offsetHeight > innerHeight ? r.top - m.offsetHeight : r.bottom) + "px";
  m.querySelector("button")?.focus();
}
function trackMenu(e, id, userId, list) {
  e.stopPropagation();
  const b = (label, fn) => h("button", { role: "menuitem", onclick: () => { closeMenu(); fn(); } }, label);
  const t = S.tracks[id];
  const items = [b("Play next", () => playNext(id)), b("Add to queue", () => addToQueue(id)), h("hr"),
    h("div", { class: "label" }, "Add to playlist"),
    b("+ New playlist…", () => newPlaylist([id])),
    ...Object.entries(S.user).map(([pid, p]) => b(p.name, () => addTo(pid, [id])))];
  if (userId) items.push(h("hr"), b("Remove from this playlist", () => removeFrom(userId, id)));
  const inPls = S.playlists.filter(p => p.tracks.includes(id));
  if (inPls.length) items.push(h("hr"), h("div", { class: "label" }, "In playlists"),
    ...inPls.slice(0, 12).map(p => b(p.title, () => (location.hash = `#/p/${p.id}`))));
  items.push(h("hr"), b("Search this artist", () => (location.hash = `#/search/${encodeURIComponent(t[A])}`)));
  openMenu(e, items);
}
async function newPlaylist(ids = []) {
  const name = prompt("Playlist name"); if (!name?.trim()) return;
  const p = await api("/api/user-playlists", { method: "POST", body: JSON.stringify({ name }) });
  S.user[p.id] = { name: p.name, tracks: [] };
  if (ids.length) await addTo(p.id, ids); else toast("Playlist created");
  renderNav();
}
async function addTo(pid, ids) {
  const r = await api(`/api/user-playlists/${pid}/tracks`, { method: "POST", body: JSON.stringify({ ids }) });
  S.user[pid].tracks = r.tracks; renderNav();
  toast(r.added ? `Added to ${S.user[pid].name}` : `Already in ${S.user[pid].name}`);
}
async function removeFrom(pid, id) {
  const ids = S.user[pid].tracks.filter(x => x !== id);
  const r = await api(`/api/user-playlists/${pid}/tracks`, { method: "PUT", body: JSON.stringify({ ids }) });
  S.user[pid].tracks = r.tracks; renderNav(); route();
}
async function renamePlaylist(pid) {
  const name = prompt("New name", S.user[pid].name); if (!name?.trim()) return;
  await api(`/api/user-playlists/${pid}`, { method: "PATCH", body: JSON.stringify({ name }) });
  S.user[pid].name = name.trim(); renderNav(); route();
}
async function deletePlaylist(pid) {
  if (!confirm(`Delete playlist “${S.user[pid].name}”? The music itself stays.`)) return;
  await api(`/api/user-playlists/${pid}`, { method: "DELETE" });
  delete S.user[pid]; renderNav(); location.hash = "#/all";
}
$("#new-pl").addEventListener("click", () => newPlaylist());

// ---------------------------------------------------------------- storage
async function viewStorage() {
  const main = $("#main");
  main.replaceChildren(h("p", { class: "muted" }, "Loading storage overview… (lists the whole bucket, can take a few seconds)"));
  let d;
  try { d = await api("/api/storage"); } catch (e) { main.replaceChildren(h("p", { class: "error" }, e.message)); return; }
  if (location.hash !== "#/storage") return;
  const L = d.library, tot = d.bucket.total;
  const card = (v, k) => h("div", { class: "card" }, h("div", { class: "v" }, v), h("div", { class: "k" }, k));
  const bars = (entries, valueFn, labelFn) => {
    const max = Math.max(1, ...entries.map(valueFn));
    return h("div", { class: "bars" }, entries.map(e => h("div", { class: "bar" },
      h("div", {}, e.name), h("div", { class: "track" }, h("div", { class: "fill", style: `width:${(valueFn(e) / max * 100).toFixed(1)}%` })),
      h("div", { class: "val" }, labelFn(e)))));
  };
  const groups = Object.entries(d.bucket.groups).map(([name, g]) => ({ name, ...g })).sort((a, b) => b.bytes - a.bytes);
  const formats = Object.entries(L.formats).map(([name, f]) => ({ name, ...f }));
  const tags = Object.entries(L.tags).map(([name, n]) => ({ name, n }));
  const plRows = d.playlists.map(p => h("tr", {}, h("td", {}, p.title),
    h("td", { class: "muted" }, p.kind === "themed" ? "folder" : "listen"),
    h("td", { class: "r" }, `${fmtNum(p.available)} / ${fmtNum(p.tracks)}`),
    h("td", { class: "r" }, fmtNum(p.flac)), h("td", { class: "r" }, fmtBytes(p.bytes))));
  main.replaceChildren(
    h("div", { class: "hero" }, h("div", {}, h("div", { class: "kind" }, "Overview"), h("h1", {}, "Storage"),
      h("div", { class: "muted" }, `Catalogue built ${new Date(d.catalog_generated).toLocaleString()} · bucket listed ${new Date(d.computed * 1000).toLocaleTimeString()}`))),
    h("div", { class: "cards" },
      card(fmtBytes(tot.bytes), "used in bucket"), card(fmtNum(tot.objects), "objects in bucket"),
      card(fmtNum(L.unique_tracks), "unique tracks"),
      card(fmtNum(L.formats.flac?.tracks || 0), "lossless (FLAC)"),
      card(fmtNum(L.covers), "with cover art"),
      card(fmtNum(d.missing.total), "unavailable on YouTube")),
    h("h2", { class: "section-title" }, "Bucket by type"),
    bars(groups, g => g.bytes, g => `${fmtBytes(g.bytes)} · ${fmtNum(g.objects)}`),
    h("h2", { class: "section-title" }, "Unique tracks by format"),
    bars(formats, f => f.bytes, f => `${fmtNum(f.tracks)} · ${fmtBytes(f.bytes)}`),
    h("h2", { class: "section-title" }, "Tag source"),
    bars(tags, t => t.n, t => fmtNum(t.n)),
    h("p", { class: "muted small" }, "musicbrainz = matched; youtube-title = parsed from the video title; override = overrides.toml. Tracks in several playlists are stored once per folder, so the bucket holds more than the unique-track total."),
    h("h2", { class: "section-title" }, "Per playlist"),
    h("table", { class: "table" }, h("thead", {}, h("tr", {}, h("th", {}, "Playlist"), h("th", {}, "Type"),
      h("th", { class: "r" }, "Downloaded / total"), h("th", { class: "r" }, "FLAC"), h("th", { class: "r" }, "Size"))),
      h("tbody", {}, plRows)),
    h("h2", { class: "section-title" }, `Unavailable on YouTube (${fmtNum(d.missing.total)}, ${fmtNum(d.missing.permanent)} permanent)`),
    h("table", { class: "table" }, h("tbody", {}, d.missing.examples.map(m => h("tr", {},
      h("td", {}, h("a", { href: `https://www.youtube.com/watch?v=${m.id}`, target: "_blank", rel: "noopener" }, m.title || m.id)),
      h("td", { class: "muted small" }, (m.error || "").replace(/^ERROR: \[youtube\] [\w-]+: /, "")))))));
}

// ---------------------------------------------------------------- silkscreen inks
// Palettes are computed on the server (build -> inks.py): paper + two inks (+ spot),
// from the sleeve, else the label's livery, else the playlist's station colours.
const INK = 9;
const INK_WHY = { sleeve: v => `Inks pulled from the sleeve${v ? ` of ${v}` : ""}`,
                  label: v => `No sleeve: ${v} label livery`,
                  station: v => `No sleeve: station colours of the “${v}” playlist` };
function applyInks(t) {
  const ink = t && t[INK], root = document.documentElement.style, tag = $("#np-inks");
  // set in one go, no transitions: a hard cut, like pulling the next print
  if (ink) {
    const [paper, a, b, spot, src, via] = ink;
    root.setProperty("--ss-paper", paper); root.setProperty("--ss-ink", a);
    root.setProperty("--ss-ink2", b); root.setProperty("--ss-spot", spot || b);
    document.documentElement.dataset.inks = src + (spot ? " spot" : "");
    tag.textContent = `inks: ${src}`; tag.title = INK_WHY[src](via) + (spot ? " · with a spot ink" : "");
  } else {
    ["--ss-paper", "--ss-ink", "--ss-ink2", "--ss-spot"].forEach(k => root.removeProperty(k));
    document.documentElement.dataset.inks = "house";
    tag.textContent = "inks: house"; tag.title = "No sleeve, label or station colours yet: house inks";
  }
  tag.hidden = false;
}

// ---------------------------------------------------------------- liner notes
const linerCache = {};
let linerFor = null;
const fmtWhen = iso => { if (!iso) return "";
  const d = new Date(iso); return isNaN(d) ? iso : d.toLocaleString(undefined,
    { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }); };
const ext = (href, text) => h("a", { href, target: "_blank", rel: "noopener noreferrer" }, text);
async function loadLiner(id) {
  linerFor = id;
  const body = $("#liner-body");
  if (!linerCache[id]) {
    body.replaceChildren(h("p", { class: "muted" }, "Reading the sleeve…"));
    try { linerCache[id] = await api(`/api/notes/${encodeURIComponent(id)}`); }
    catch { body.replaceChildren(h("p", { class: "muted" }, "No notes for this track.")); return; }
  }
  if (linerFor === id) body.replaceChildren(...renderLiner(id, linerCache[id]));
}
function renderLiner(id, d) {
  const n = d.notes || {}, r = n.release, t = S.tracks[id], out = [];
  const row = (k, ...v) => h("div", { class: "ln-row" }, h("dt", {}, k), h("dd", {}, ...v));
  const mb = (kind, mbid, text) => mbid ? ext(`https://musicbrainz.org/${kind}/${mbid}`, text) : null;
  const sec = [];
  if (r) {
    sec.push(row("Release", h("span", { class: "ln-strong" }, r.title || "—"),
      [r.date, r.country, r.format].filter(Boolean).length
        ? h("span", { class: "muted" }, " · " + [r.date, r.country, r.format].filter(Boolean).join(" · ")) : null));
    if (t[OR]?.[0]) sec.push(row("First released", t[OR][0],
      h("span", { class: "muted" }, ` · this copy ${copyYear(t)}${t[OR][2] ? " " + t[OR][2] : ""}`)));
    if (r.track) sec.push(row("Track", `${r.disc && r.disc > 1 ? `disc ${r.disc}, ` : ""}track ${r.track}`));
    sec.push(row("Label", r.labels.length
      ? r.labels.map((l, i) => h("span", { class: "ln-label" }, i ? " / " : "", l.name || "[no label]",
          l.catno ? h("span", { class: "ln-cat" }, l.catno) : null))
      : h("span", { class: "muted" }, "not listed on MusicBrainz")));
    if (r.barcode) sec.push(row("Barcode", h("span", { class: "ln-cat" }, r.barcode)));
    sec.push(row("MusicBrainz", mb("release", r.mbid, "release"), " · ", mb("release-group", r.group, "album"),
      r.recording ? [" · ", mb("recording", r.recording, "recording")] : null));
  } else {
    sec.push(row("Release", h("span", { class: "muted" },
      "no MusicBrainz match — tags come from the YouTube title")));
    if (t[OR]?.[0]) sec.push(row("First released", t[OR][0], h("span", { class: "muted" }, " · year from the video title")));
  }
  const y = n.youtube || {};
  sec.push(row("Source", ext(y.url, y.title || y.id), y.channel ? h("span", { class: "muted" }, ` · ${y.channel}`) : null));
  const pls = n.playlists || [];
  if (pls.length) sec.push(row("Playlists",
    ...pls.map((p, i) => h("span", { class: p.home ? "ln-home" : "" }, i ? ", " : "",
      ext(p.url, p.title), p.home && pls.length > 1 ? h("span", { class: "muted" }, " (filed here)") : null))));
  const f = n.file || {}, q = qualityText(t);
  sec.push(row("This copy", `${q.text}`, h("span", { class: "muted" }, ` · from ${f.origin || "YouTube"}`)));
  if (n.tags) sec.push(row("Cover", { coverartarchive: "Cover Art Archive", youtube: "YouTube thumbnail",
    override: "set by hand", none: "none" }[n.tags.cover] || n.tags.cover || "—"));
  out.push(h("dl", { class: "ln-dl" }, ...sec));
  const hist = n.history || [];
  if (hist.length) {
    out.push(h("div", { class: "ln-head" }, "History"));
    out.push(h("ol", { class: "ln-hist" }, ...hist.map(e => h("li", {},
      h("time", { datetime: e.date || "" }, fmtWhen(e.date) || "date not recorded"),
      h("span", { class: "ln-what" }, e.url ? ext(e.url, e.what) : e.what),
      e.detail ? h("span", { class: "muted ln-detail" }, e.detail) : null))));
  }
  return out;
}
$("#liner").addEventListener("toggle", e => { if (e.target.open && cur()) loadLiner(cur()); });

// ---------------------------------------------------------------- themes
const BRAND = { silkscreen: "Silkscreen", dark: "tapedeck", light: "tapedeck", devo: "De-evolution", eggpunk: "Egg Radio",
                velvet: "White Light" };
function applyTheme(t) {
  if (!BRAND[t]) t = "dark";
  document.documentElement.dataset.theme = t; localStorage.setItem("theme", t);
  $("#theme").value = t; $("#brand-name").textContent = BRAND[t];
}
$("#theme").addEventListener("change", e => applyTheme(e.target.value));
applyTheme(document.documentElement.dataset.theme || "dark");

// ---------------------------------------------------------------- start
boot().catch(() => {});
