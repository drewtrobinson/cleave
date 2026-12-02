// Cleave browser integration — the equivalent of IDM's "IDM Integration Module".
//
// 1. Every download the browser starts is paused, offered to Cleave (with the
//    page's cookies, referrer and user agent so logged-in downloads keep
//    working), and cancelled in the browser if Cleave accepted it. If Cleave
//    isn't running, the browser download simply carries on.
// 2. Video grabber: videos a page loads (HLS .m3u8 streams and video files) are
//    noticed and listed in the toolbar pop-up, with a count on the icon.
// 3. "Download all links": sends every link on the page to Cleave, which shows
//    a list to pick from.

const API = "http://127.0.0.1:9614";
const DEFAULTS = {
  enabled: true,
  // like IDM's "Automatically start downloading the following file types"
  types: "zip rar 7z gz tar xz bz2 iso img dmg exe msi apk deb rpm pdf mp4 mkv avi mov webm mp3 flac wav m4a bin m3u8 mpd meta4 metalink",
};

async function settings() {
  return { ...DEFAULTS, ...(await chrome.storage.local.get(Object.keys(DEFAULTS))) };
}

// Signed links (GitHub releases, S3, Azure) end in a random ID and carry the real
// name in the query string, e.g. ?response-content-disposition=attachment; filename=x.zip
function nameInQuery(url) {
  try {
    const q = new URL(url).searchParams;
    for (const key of ["response-content-disposition", "rscd", "content-disposition"]) {
      const m = (q.get(key) || "").match(/filename\*?\s*=\s*(?:[^']*'[^']*')?"?([^";]+)"?/i);
      if (m) return decodeURIComponent(m[1].trim());
    }
  } catch {}
  return "";
}

function extOf(item) {
  // Chrome usually hasn't settled on a name yet when the download starts.
  const known = (item.filename || "").split(/[\\/]/).pop() ||
                nameInQuery(item.finalUrl || "") || nameInQuery(item.url || "");
  const guess = known || decodeURIComponent(new URL(item.finalUrl || item.url).pathname.split("/").pop() || "");
  const m = guess.toLowerCase().match(/\.([a-z0-9]{1,5})$/);
  // Only pass on a real name; otherwise Cleave asks the server (Content-Disposition).
  return { name: known, ext: m ? m[1] : "" };
}

async function cookieHeader(url) {
  try {
    const cookies = await chrome.cookies.getAll({ url });
    return cookies.map(c => `${c.name}=${c.value}`).join("; ");
  } catch { return ""; }
}

async function post(path, body) {
  try {
    const r = await fetch(`${API}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Cleave": "1" },
      body: JSON.stringify(body),
    });
    if (r.ok) return { ok: true };
    let msg = `Cleave answered ${r.status}`;
    try { msg = (await r.json()).error || msg; } catch {}
    return { ok: false, error: msg };
  } catch {
    return { ok: false, error: "Cleave isn't running." };
  }
}

// `url` is the link that was clicked; `finalUrl` is where the browser ended up
// after redirects. Cleave tries the clicked link first: download sites (moddb,
// SourceForge, …) redirect it to a freshly signed mirror link, while the
// browser's own mirror link may already be tied to the download we're taking
// over. Each link gets only its own site's cookies.
async function sendToCleave({ url, finalUrl = null, referrer = "", filename = null, kind = null }) {
  const isHttp = u => /^https?:/i.test(u || "");
  if (!isHttp(url)) { url = finalUrl; finalUrl = null; }
  if (!isHttp(url)) return { ok: false, error: "not a web link" };
  if (!isHttp(finalUrl) || finalUrl === url) finalUrl = null;
  return post("/api/add", {
    url, finalUrl, referrer: referrer || "", filename: filename || null, kind,
    cookies: await cookieHeader(url),
    finalCookies: finalUrl ? await cookieHeader(finalUrl) : "",
    userAgent: navigator.userAgent,
  });
}

// ---------------------------------------------------------------- downloads
chrome.downloads.onCreated.addListener(async item => {
  const cfg = await settings();
  const url = item.finalUrl || item.url;
  if (!cfg.enabled || !/^https?:/i.test(url)) return;   // skip blob:, data:, file:
  if (item.state && item.state !== "in_progress") return;
  const { name, ext } = extOf(item);
  const types = cfg.types.split(/[\s,]+/).filter(Boolean);
  if (ext && !types.includes(ext)) return;
  try { await chrome.downloads.pause(item.id); } catch {}
  const r = await sendToCleave({ url: item.url, referrer: item.referrer, filename: name || null, finalUrl: item.finalUrl });
  if (r.ok) {
    try { await chrome.downloads.cancel(item.id); await chrome.downloads.erase({ id: item.id }); } catch {}
  } else {
    try { await chrome.downloads.resume(item.id); } catch {}
  }
});

// ------------------------------------------------------------ video grabber
const HLS_RE = /\.m3u8(\?|#|$)/i;
const DASH_RE = /\.mpd(\?|#|$)/i;
const VIDEO_FILE_RE = /\.(mp4|webm|mkv|mov|m4v|flv)(\?|#|$)/i;
const SEGMENT_RE = /\.(ts|m4s|aac|vtt|key)(\?|#|$)/i;

function header(details, name) {
  const h = (details.responseHeaders || []).find(x => x.name.toLowerCase() === name);
  return h ? h.value : "";
}

// Detections arrive in bursts; handle them one at a time so none are lost.
let videoChain = Promise.resolve();
function rememberVideo(tabId, video) {
  videoChain = videoChain.then(() => storeVideo(tabId, video)).catch(() => {});
  return videoChain;
}
function forgetVideos(tabId) {
  videoChain = videoChain.then(async () => {
    await chrome.storage.session.remove(`videos:${tabId}`);
    chrome.action.setBadgeText({ tabId, text: "" });
  }).catch(() => {});
}

async function storeVideo(tabId, video) {
  if (tabId < 0) return;
  const key = `videos:${tabId}`;
  const list = (await chrome.storage.session.get(key))[key] || [];
  if (list.some(v => v.url === video.url)) return;
  list.push(video);
  while (list.length > 40) list.shift();
  await chrome.storage.session.set({ [key]: list });
  chrome.action.setBadgeBackgroundColor({ tabId, color: "#2f7fe0" });
  chrome.action.setBadgeText({ tabId, text: String(list.length) });
}

chrome.webRequest.onHeadersReceived.addListener(details => {
  if (details.statusCode >= 400) return;
  const url = details.url;
  const ctype = header(details, "content-type").toLowerCase();
  const size = parseInt(header(details, "content-length") || "0", 10);
  if (HLS_RE.test(url) || ctype.includes("mpegurl")) {
    rememberVideo(details.tabId, { url, kind: "hls", label: "Video stream (HLS)", time: Date.now() });
  } else if (DASH_RE.test(url) || ctype.includes("dash+xml")) {
    rememberVideo(details.tabId, { url, kind: "dash", label: "Video stream (DASH)", time: Date.now() });
  } else if (!SEGMENT_RE.test(url) && (ctype.startsWith("video/") || VIDEO_FILE_RE.test(url)) &&
             (size > 1_000_000 || details.statusCode === 206)) {
    // players fetch big files in byte ranges (206); count each file once
    const clean = url.replace(/([?&])(range|bytes|rn|rbuf)=[^&]*/gi, "$1");
    rememberVideo(details.tabId, { url: clean, kind: "file", label: (ctype || "video").replace("video/", "").toUpperCase() + " video", time: Date.now() });
  }
}, { urls: ["<all_urls>"], types: ["media", "xmlhttprequest", "other"] }, ["responseHeaders"]);

// A new page is starting in the tab: forget the previous page's videos. This
// fires before any of the new page's requests (tabs.onUpdated can come later).
chrome.webRequest.onBeforeRequest.addListener(details => {
  if (details.tabId >= 0) forgetVideos(details.tabId);
}, { urls: ["<all_urls>"], types: ["main_frame"] });
chrome.tabs.onRemoved.addListener(tabId => forgetVideos(tabId));

function titleToName(title) {
  return (title || "video").replace(/[\\/:*?"<>|\x00-\x1f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, 120) || "video";
}

async function downloadVideo(tabId, video) {
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  const name = titleToName(tab && tab.title);
  return sendToCleave({
    url: video.url, referrer: tab ? tab.url : "", kind: video.kind,
    filename: video.kind === "hls" || video.kind === "dash" ? `${name}.mp4` : null,
  });
}

// ------------------------------------------------------ download all links
async function grabLinks(tab) {
  let links = [];
  try {
    const [res] = await chrome.scripting.executeScript({
      target: { tabId: tab.id, allFrames: false },
      func: () => {
        const out = [];
        const add = (u, t) => { if (u) out.push({ url: u, text: (t || "").replace(/\s+/g, " ").trim().slice(0, 200) }); };
        document.querySelectorAll("a[href], area[href]").forEach(a => add(a.href, a.textContent || a.title));
        document.querySelectorAll("img[src], video[src], audio[src], source[src]").forEach(e => add(e.currentSrc || e.src, e.alt || e.title));
        return out.slice(0, 5000);
      },
    });
    links = (res && res.result) || [];
  } catch (e) {
    return { ok: false, error: "This page can't be read (browser pages and the Web Store are off-limits)." };
  }
  if (!links.length) return { ok: false, error: "No links on this page." };
  const hosts = [...new Set(links.map(l => { try { return new URL(l.url).hostname; } catch { return null; } }).filter(Boolean))].slice(0, 25);
  const cookies = {};
  for (const h of hosts) {
    const c = await cookieHeader(`https://${h}/`);
    if (c) cookies[h] = c;
  }
  return post("/api/grab", { pageUrl: tab.url, title: tab.title, links, cookies, userAgent: navigator.userAgent });
}

// ------------------------------------------------------------ menus & popup
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({ id: "cleave-link", title: "Download with Cleave", contexts: ["link", "video", "audio"] });
  chrome.contextMenus.create({ id: "cleave-all", title: "Download all links with Cleave", contexts: ["page"] });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId === "cleave-all") {
    await grabLinks(tab);
    return;
  }
  const url = info.linkUrl || info.srcUrl;
  if (url && /^https?:/i.test(url)) await sendToCleave({ url, referrer: tab && tab.url });
});

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  (async () => {
    if (msg.type === "download-video") reply(await downloadVideo(msg.tabId, msg.video));
    else if (msg.type === "grab-links") reply(await grabLinks(await chrome.tabs.get(msg.tabId)));
    else reply({ ok: false, error: "unknown request" });
  })();
  return true; // reply asynchronously
});
