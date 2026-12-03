Cleave - download manager
=========================

Run Cleave.exe. Nothing to install, and Python isn't needed.

Portable: settings and the download list are kept in the "Cleave Data"
folder next to Cleave.exe, so you can move this whole folder (even to a USB
stick) and everything comes with it.

Getting around
  - Paste a link into the bar at the top and press Enter. The file's details
    open underneath; choose Download or Later. Paste several links to queue
    them all at once.
  - Each download is a card. Its progress bar is split into the piece each
    connection is fetching. Use the buttons on the right to pause or resume,
    open the details (connections, speed limit, what to do when it finishes)
    or the ... menu. Right-click works too.
  - The ... button at the top right has the queue, speed limit, scheduler,
    "grab links from a page", updates and Quit. The gear opens Settings.
  - Keyboard: Up/Down, Space to pause or resume, Enter, Delete, Ctrl+F to
    search, Ctrl+N to add a link, Ctrl+Q to quit.

Tray and startup
  - Closing the window keeps Cleave running in the system tray. Double-click
    the icon to open it again; right-click it for Add download, Stop all
    downloads and Exit.
  - Settings > General > "Start Cleave in the background when I sign in" makes
    it start hidden in the tray every time you log in to Windows.
  - Settings > General > "Add Cleave to Desktop and Start menu" creates shortcuts.
  - Opening Cleave.exe while it's already running just brings its window back.

Browser extension (Chrome, Edge, Brave)
  1. Go to chrome://extensions (edge://extensions in Edge).
  2. Turn on Developer mode.
  3. Click "Load unpacked" and choose the "Browser Extension" folder here.
  Downloads you start in the browser are then handed to Cleave while it's
  running. Click the extension's icon to download videos playing on a page,
  or right-click a page > "Download all links with Cleave".

New in 1.6.1
  - HTTPS certificates are now checked by Windows, the way your browser does.
    This fixes "CERTIFICATE_VERIFY_FAILED" when checking for updates or
    downloading on some PCs.

New in 1.6
  - There's now also an installer, Cleave-setup.exe, for a normal Start menu
    install with an uninstaller. This portable version keeps working as before.

New in 1.5.1
  - When a server turns extra connections away, Cleave no longer stays on one
    connection for the rest of the download: it keeps trying to add more and
    the card says when the server is limiting them.

New in 1.5
  - A new look: an add bar instead of a toolbar, download cards with a split
    progress bar, details that open inside a card, filters and search, and
    notices in the corner instead of pop-up windows. Light and dark.
  - Sizes follow Windows display scaling (125 %, 150 %, ...).
  - Updates now come from the public repository github.com/drewtrobinson/cleave,
    so no token is needed.

Earlier versions added mirrors and Metalink, virus scanning, dark mode,
self-updating, the video and link grabbers, clipboard catching, "when done"
actions and timed speed limits. See the release notes on GitHub.

Windows SmartScreen may warn about an unrecognised app the first time,
because this build isn't code-signed. Choose "More info" > "Run anyway".
