const DEFAULT_TYPES = "zip rar 7z gz tar xz bz2 iso img dmg exe msi apk deb rpm pdf mp4 mkv avi mov webm mp3 flac wav m4a bin m3u8 mpd meta4 metalink";
const $ = id => document.getElementById(id);

function say(text, ok) {
  $("msg").textContent = text;
  $("msg").className = ok ? "ok" : "err";
}

chrome.storage.local.get(["enabled", "types"]).then(s => {
  $("enabled").checked = s.enabled !== false;
  $("types").value = s.types || DEFAULT_TYPES;
});
$("enabled").onchange = e => chrome.storage.local.set({ enabled: e.target.checked });
$("types").onchange = e => chrome.storage.local.set({ types: e.target.value });

fetch("http://127.0.0.1:9614/api/ping")
  .then(r => r.json())
  .then(() => { $("state").textContent = "running"; $("state").className = "ok"; })
  .catch(() => { $("state").textContent = "not running"; });

function shortName(url) {
  try {
    const u = new URL(url);
    const parts = u.pathname.split("/").filter(Boolean);
    let name = decodeURIComponent(parts.pop() || u.hostname);
    if (/^(index|master|playlist|manifest|prog_index|stream|dash)\.(m3u8|mpd)$/i.test(name) && parts.length) name = parts.pop() + "/" + name;
    return name;
  } catch { return url; }
}

(async () => {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab) return;
  const key = `videos:${tab.id}`;
  const list = (await chrome.storage.session.get(key))[key] || [];
  if (list.length) {
    const box = $("videos");
    box.textContent = "";
    // streams first: a master playlist is usually the first one seen
    const isStream = v => v.kind === "hls" || v.kind === "dash";
    const ordered = [...list.filter(isStream), ...list.filter(v => !isStream(v))];
    for (const v of ordered) {
      const row = document.createElement("div");
      row.className = "video";
      const meta = document.createElement("div");
      meta.className = "meta";
      const name = document.createElement("div");
      name.className = "name";
      name.textContent = shortName(v.url);
      name.title = v.url;
      const kind = document.createElement("div");
      kind.className = "kind";
      kind.textContent = v.label;
      meta.append(name, kind);
      const btn = document.createElement("button");
      btn.className = "primary";
      btn.textContent = "Download";
      btn.onclick = async () => {
        btn.disabled = true;
        const r = await chrome.runtime.sendMessage({ type: "download-video", tabId: tab.id, video: v });
        btn.textContent = r.ok ? "Sent ✓" : "Retry";
        btn.disabled = r.ok;
        say(r.ok ? "Sent to Cleave." : r.error, r.ok);
      };
      row.append(meta, btn);
      box.append(row);
    }
  }
  $("grab").onclick = async () => {
    $("grab").disabled = true;
    const r = await chrome.runtime.sendMessage({ type: "grab-links", tabId: tab.id });
    $("grab").disabled = false;
    say(r.ok ? "Sent. Pick the links in the Cleave window." : r.error, r.ok);
  };
})();
