# Cleave

Cleave is a fast, resumable download manager. It splits every download across parallel connections, keeps a queue, catches downloads and videos from your browser, and resumes where it left off. The engine uses only the Python standard library (3.9+) and runs on Windows, macOS and Linux; the standalone Windows app is one portable `Cleave.exe` with a system tray icon.

**Get it** from the [latest release](https://github.com/drewtrobinson/cleave/releases/latest), either way:

- **`Cleave-setup.exe`** installs Cleave like any Windows program: Start menu entry, optional desktop icon and "start when I sign in", an uninstaller in Settings ▸ Apps. No admin rights needed (it installs for you only, unless you choose everyone). Settings and the download list are kept in `%APPDATA%\Cleave`, and updates install themselves by running the new installer.
- **`Cleave-portable.zip`**: unzip it anywhere and run `Cleave.exe`. Everything stays in a `Cleave Data` folder next to it, so it works from a USB stick.

**[Code signing policy](CODE_SIGNING_POLICY.md)** · **[Privacy](PRIVACY.txt)** · **[License: MIT](LICENSE)**

## How it works

The technique was made popular by Internet Download Manager (IDM), and it comes from one idea: **one file, many HTTP connections, each fetching a different byte range**. The rest of the program supports that idea.

1. **Probe.** Cleave asks the server for the file with a `Range` header. If the reply is `206 Partial Content`, the server can serve slices, and `Content-Range: bytes 0-0/TOTAL` gives the full size.
2. **Dynamic segmentation with the "in-half" rule.** Most accelerators cut the file into N equal pieces before they start. Cleave starts with one segment instead. Each time a connection becomes free, it finds the segment with the most bytes left, splits it in half, and gives the back half to the free connection. Fast connections keep taking work from slow ones, so all connections stay busy until the end. The download never stalls on the last slow chunk.
3. **Connection reuse.** A connection that finishes its segment stays open (HTTP keep-alive) and starts the next segment right away. There's no new TCP/TLS handshake or login for each segment.
4. **Resume.** The position of every segment is saved. After a pause, a crash or a lost connection, only the missing bytes are fetched again. The ETag, Last-Modified date and size are checked first so that a changed file isn't stitched together from two versions.
5. **Error recovery.** If a connection fails, its segment goes back into the pool and is retried with back-off, sometimes by another connection.
6. **Assembly.** Many accelerators download segments into temp files and join them at the end. Cleave writes every segment directly into one pre-allocated file at the right offset, so there's nothing to join.
7. **Around the engine:** a queue with a limit on simultaneous downloads, a scheduler, a global speed limiter, and browser integration. The browser extension hands each download to the app together with the page's cookies, referrer and user agent, so downloads that need a login keep working.

## Features and where they're implemented

| Feature | Cleave | Where |
|---|---|---|
| Multi-connection acceleration | ✅ up to N connections per file | `engine.py` |
| Dynamic segmentation, in-half rule | ✅ starts with 1 segment, splits the largest in half | `Download._assign` |
| Connection reuse | ✅ keep-alive connection per worker | `engine.Connection` |
| Pause / resume / crash recovery | ✅ `.cleave.json` state, ETag/size validation | `_save_state` / `_load_state` |
| Error recovery | ✅ per-segment retries, exponential back-off, `If-Range` | `_worker` |
| Servers that limit connections per user | ✅ extra connections step aside; downloads from the same server share connections; a download that can't start waits or retries | `Download.release_connection`, `Manager._retry_later` |
| Redirects, signed URLs, proxies | ✅ re-resolves expired redirect targets; honours `HTTP(S)_PROXY` | `Connection.request` |
| Servers without Range / unknown size | ✅ falls back to one stream | `_run` |
| Speed limiter | ✅ global token bucket | `RateLimiter` |
| Download queue | ✅ max simultaneous downloads | `manager.py` |
| Scheduler | ✅ start at a set time | `Manager`, `--at 23:30` |
| Batch download | ✅ `cleave add -i urls.txt` | `cli.py` |
| Browser integration | ✅ MV3 extension, cookies + referrer + UA, right-click menu, file-type filter | `extension/` |
| Desktop window | ✅ add bar, download cards with a split progress bar, details inside each card, notices | `gui.py`, `stream.py` |
| Download list in a browser | ✅ web dashboard with a segment map | `dashboard.html` |
| Checksum verification | ✅ `--sha256`, or automatic from a Metalink file or the server's `Digest` header (SHA-512/256/1, MD5) | `_finish` |
| Download one file from several mirrors | ✅ checks each mirror has identical bytes, then spreads connections across them; faster mirrors take more of the work, failing ones are dropped | `Download._probe_mirrors`, `_pick_source` |
| Metalink (`.meta4`, `.metalink`) | ✅ versions 4 and 3: mirror list, file name and checksum | `metalink.py` |
| Server-announced mirrors | ✅ `Link: <…>; rel=duplicate` (RFC 6249) | `engine._mirror_links` |
| Virus scan after download | ✅ Microsoft Defender, or any scanner command; warns and offers to delete on a threat | `scanner.py`, `ThreatDialog` |
| Video grabber | ✅ extension spots HLS streams and video files; Cleave downloads the chunks in parallel, decrypts AES-128, picks the best quality, joins separate audio, converts to MP4 with ffmpeg | `hls.py`, `extension/` |
| Download all links (site grabber, one page) | ✅ right-click a page or use the pop-up; pick links by type in a list | `grabber.py`, `LinkGrabberDialog` |
| Clipboard monitoring | ✅ copy a link to a file and Cleave offers to download it | `automation.ClipboardWatcher` |
| Shut down / sleep / hibernate / exit when done | ✅ for the whole queue or one download, with a 60-second cancel countdown | `automation.QueueWatcher` |
| Speed limit during set hours | ✅ e.g. 09:00–17:00 or overnight | `automation.effective_rate` |
| DASH video (`.mpd`) | ✅ SegmentTemplate (numbers or timeline), SegmentList, single-file tracks; best video + audio joined | `dash.py` |
| Dark mode | ✅ Light, Dark or Follow system, switches live; dark title bars on Windows | `theme.py` |
| Update notifications | ✅ checks GitHub Releases daily; one-click update of `Cleave.exe` | `updater.py` |
| FTP, DRM-protected video, live streams | ❌ not included | |

## Standalone app (Windows)

Run **`build_exe.bat`** once. It needs Python only for the build. It sets up a private build environment, installs PyInstaller, pystray, Pillow, cryptography, truststore and certifi, and produces:

```
release\Cleave\
  Cleave.exe            ← the whole app in one file (no Python needed)
  Browser Extension\    ← load this in chrome://extensions
  README.txt
```

**Portable.** Cleave.exe keeps its settings and download list in a `Cleave Data` folder next to itself, so you can move the folder anywhere, including a USB stick. If that folder isn't writable (for example under Program Files), Cleave uses `%APPDATA%\Cleave` instead.

**System tray.**
- Closing the window keeps Cleave running in the tray, and downloads continue.
- Double-click the tray icon to reopen the window. Right-click it for **Add download…**, **Stop all downloads**, **Start queue** and **Exit**.
- The icon's tooltip shows how many files are downloading and how fast.
- While the window is hidden, finished downloads appear as Windows notifications instead of notices in the window.
- **⋯ ▸ Quit Cleave** (Ctrl+Q) or the tray's **Exit** really quits.

**Start with Windows.** Turn on **Settings ▸ General ▸ Start Cleave in the background when I sign in**. This adds a per-user entry under `HKCU\…\Run` (no admin rights needed) that starts `Cleave.exe --background`, so Cleave starts in the tray. If you move the app, the entry is updated the next time Cleave runs. **Add Cleave to Desktop and Start menu** creates shortcuts.

**One copy at a time.** Opening Cleave while it's already running brings the existing window forward.

**Running from source.** Double-click `Cleave.pyw`. For the tray, first run `pip install pystray pillow`; without them Cleave still works, and closing the window quits. Errors are written to `error.log` in the data folder.

Settings and queues from the old PyDM name, and unfinished `.pydm` downloads, are carried over automatically.

## Video grabber, link grabber, clipboard and "when done"

- **Videos.** Play a video in Chrome and the Cleave icon shows how many videos it spotted. Both streaming formats are supported: HLS (`.m3u8`) and DASH (`.mpd`). Click the icon and choose **Download** next to one. Streaming (HLS `.m3u8`) videos are downloaded chunk by chunk over several connections, decrypted if they use standard AES-128, and joined. If the site sends sound separately, it's joined too. With [ffmpeg](https://ffmpeg.org/download.html) installed (or `ffmpeg.exe` placed next to `Cleave.exe`), the result is an `.mp4`; without it you get a `.ts` file that VLC and most players open. Live streams and DRM-protected video (Netflix and the like) can't be downloaded. You can also paste an `.m3u8` address into the add bar, or run `cleave get <url.m3u8>`.
- **Download all links.** Right-click a page and choose **Download all links with Cleave**, or use **Grab all links on this page** in the pop-up. Cleave lists the links, with files pre-ticked, filters by type and text, and queues the ones you tick. Without the extension, use the globe button next to the add bar (or **⋯ ▸ Grab links from a web page…**).
- **Clipboard catching.** Copy a link to a file (`.zip`, `.exe`, `.mp4`, …) and a small "Download this copied link?" pop-up appears. Turn it off in **Settings ▸ General**.
- **When done.** **⋯ ▸ When everything finishes** can exit Cleave, sleep, hibernate or shut down, once, after the queue empties; the footer shows what's set. Each card's details have a **When done** choice for that download, which can also open the file or its folder. Sleep, hibernate and shut down give you 60 seconds to cancel.
- **Timed speed limit.** In **Settings ▸ Connection**, limit the speed only between two times, for example during working hours.

## Dark mode and updates

- **Dark mode.** **Settings ▸ General ▸ Appearance**: Follow system, Light or Dark. The window switches straight away; on Windows the title bars go dark too.
- **Updates.** Cleave checks the GitHub releases of `drewtrobinson/cleave` once a day. When there's a newer version, an **Update to …** button appears in the footer (and a tray notification when hidden). Click it to read what's new, then **Update now**. Cleave downloads the release, swaps in the new `Cleave.exe` and restarts. Downloads in progress pause and carry on afterwards. **⋯ ▸ Check for updates…** checks on demand.
- **Your own fork?** Change the update source in **Settings ▸ Updates**. A private repository needs a fine-grained token with read-only **Contents** access; on Windows it's stored encrypted for your Windows account.

## Mirrors and virus scanning

- **Mirrors.** When you add a link, open **Add mirrors ▸** in its details and paste other addresses for the same file, one per line. Cleave first checks that each mirror has the same size, supports downloading in pieces and has identical bytes in a sample from the middle, then spreads its connections across all the good ones. Because finished connections take over the largest remaining piece, faster mirrors end up doing most of the work. A mirror that keeps failing is dropped and the others carry on. A card's details show which server each connection is using.
- **Metalink.** Open a `.meta4` or `.metalink` link (many Linux distributions and open-source projects publish them) and Cleave uses every web mirror in it, names the file as the Metalink says and checks its checksum when done. Servers that announce mirrors with a `Link: rel=duplicate` header, or publish a `Digest` checksum, are used the same way automatically.
- **Virus scan.** **Settings ▸ Virus scan.** On by default when Microsoft Defender is available. By default Cleave scans programs, archives and documents when they finish; you can choose every file instead. Another scanner can be used by entering its command, with `%f` for the file (exit code 0 = clean, 1 = threat, as ClamAV does). A card says "scanned, clean" or shows the threat in red; a threat brings up a warning with **Delete file** and **Keep**. Right-click a finished download ▸ **Scan for viruses** to scan it again.

## Desktop window (`cleave gui`)

```bash
python -m cleave gui        # or `cleave-gui` after pip install .
```

- **Add bar.** Paste a link and press Enter (or Ctrl+V anywhere in the list). The file's details open right underneath: name, folder, size, whether it can resume and optional mirrors, with **Download**, **Later** and **Cancel**. Pasting several links at once queues them all. Ctrl+N or Ctrl+L jumps to the add bar.
- **Cards.** Each download is a card: a coloured file-type badge, the name, and a line with progress, speed, time left and connections. The progress bar is split into the piece each connection is fetching, so you can watch them work. Newest downloads are at the top.
- **Buttons on each card:** pause or resume (or try again, or show in folder when finished), **details** and **⋯** for everything else. Right-click works too.
- **Details** open inside the card: the address (with **Copy**), where it's saved (with **Show in folder**), what the server allows, a live bar for every connection, a speed limit for just this download, and what to do when it finishes.
- **Filters:** All, In progress, Done and Problems, a file-type menu and a search box (Ctrl+F).
- **Keyboard:** ↑/↓ to move, Space to pause or resume, Enter to open a finished file or show details, Delete to remove, Ctrl+A to select all, Ctrl+, for Settings.
- **Footer:** total speed and what's downloading or waiting, the speed limit (click to change), the queue (click to pause or start it), what happens when everything finishes, and whether the browser extension can reach Cleave.
- **Notices** in the corner replace pop-up windows: a finished download offers **Open** and **Show in folder**.
- **⋯ menu:** add links from a text file, grab links from a page, queue controls, speed limit, scheduler, settings, check for updates, quit.
- Closing the window saves the queue. Unfinished downloads resume the next time Cleave opens.

While the window is open it also runs the local API, so the browser extension keeps working. A download handed over by the browser appears at the top of the list, highlighted.

tkinter comes with the Python installers for Windows and macOS. On Debian or Ubuntu, install it with `sudo apt install python3-tk`.

## Quick start

```bash
# one-off download with an segment map; Ctrl+C pauses, rerun to resume
python -m cleave get https://example.com/big.iso -c 8 --limit 5M

# run the download manager (queue + scheduler + dashboard + extension API)
python -m cleave serve -o ~/Downloads
#   then open http://127.0.0.1:9614/

# queue URLs on the running manager, optionally scheduled
python -m cleave add https://example.com/a.zip https://example.com/b.zip
python -m cleave add -i urls.txt --at 02:00
```

`pip install .` also installs a `cleave` command.

Run `cleave get` to see the segment map: `█` downloaded, `▒` partly downloaded, `░` not yet downloaded, `│` where a segment starts.

### Browser extension (Chrome / Edge / Brave)

1. Start `cleave serve`.
2. Open `chrome://extensions`, turn on **Developer mode**, click **Load unpacked**, and select the `extension/` folder.
3. Downloads of the listed file types now go to Cleave. If Cleave isn't running, the browser downloads the file as usual. Right-click any link and choose **Download with Cleave** to send it manually.

## Security of the local API

Any website you visit can try to send requests to `localhost`. The API therefore:

- listens on `127.0.0.1` only,
- rejects any `Host` header other than `127.0.0.1` or `localhost` (blocks DNS rebinding),
- requires an `X-Cleave: 1` header on every POST (a cross-site page can only add it after a CORS preflight, and preflights are approved only for browser-extension origins),
- accepts only `http(s)` URLs.

File names are sanitised so a server can't write outside the download folder. The saved queue (`queue.json` in the data folder) can contain cookies, so on Linux and macOS it is created readable by you only (mode `0600`). Cookies are only sent to the site they came from.

## Tests

```bash
python -m unittest tests.test_cleave tests.test_features tests.test_updates tests.test_mirrors -v   # 91 tests
xvfb-run python tests/gui_check.py         # drives the real window, incl. tray, themes, updates, mirrors, scanning (85 checks)
xvfb-run python tests/extension_check.py   # loads the extension in real Chrome (13 checks)
```

The tests run against `tests/rangeserver.py`, a local server that supports ranges, keep-alive, per-connection throttling, a deliberately slow second half, random and forced dropped connections, redirects, chunked responses and Content-Disposition. The tests check:

- the output is byte-exact,
- the in-half split order,
- that connections are reused when speeds differ,
- that pause/resume doesn't download finished bytes again,
- recovery from dropped connections,
- fallback for servers without Range or a known size,
- restart when the ETag changes,
- the speed limit,
- `file (1).bin` naming,
- filename path-traversal protection,
- the queue's max-active limit, scheduled starts and survival across a restart,
- API origin and host checks,
- mirrors: work spread across servers, faster mirrors doing more, a dying mirror dropped, mirrors with different size or content rejected, Metalink 3/4 parsing and downloads, `Link`/`Digest` headers, checksum mismatches,
- the virus scan: Defender and custom-command results, which files are scanned, the queue scanning finished downloads.

## Extending

- **Native messaging** instead of the localhost API: register a native host manifest that runs a small script forwarding to `Manager`.

## Code signing policy

Free code signing provided by [SignPath.io](https://signpath.io), certificate by [SignPath Foundation](https://signpath.org) (applied for; until it's accepted, releases are unsigned). Who may commit, review and approve signing, what gets signed and how is in [CODE_SIGNING_POLICY.md](CODE_SIGNING_POLICY.md).

## Privacy

Cleave collects no personal data. Besides the downloads you start, it contacts only GitHub, to check for new versions of itself, and you can turn that off in **Settings ▸ Updates**. Details: [PRIVACY.txt](PRIVACY.txt).

## License

Cleave is open source under the [MIT License](LICENSE). The Windows app bundles Python (PSF License) and these open-source libraries: pystray (LGPL-3.0), Pillow (MIT-CMU), cryptography (Apache-2.0 / BSD), truststore (MIT) and certifi (MPL-2.0).

