# Architecture

## Overview

Simple IPTV Player is a layered PyQt6 desktop app. The app starts in `app/main.py`, wires repositories, services, controllers, and the main Qt window, then keeps runtime state inside Qt controllers, domain services, and a local SQLite database.

There is no frontend/backend split. Everything runs in one desktop process.

## Layer Responsibilities

| Layer | Paths | Responsibility |
|-------|-------|----------------|
| Startup | `app/main.py` | Configure logging, create `QApplication`, install the exception hook, wire dependencies, show startup/VLC dialogs, open `MainWindow`. |
| Domain | `core/models.py`, `core/errors.py`, `core/services/` | Typed models, channel/source identity, settings shape, service-level validation, source loading, EPG lookup, favorites/history/settings behavior. |
| Infrastructure | `infra/db/`, `infra/parsers/`, `infra/providers/`, `infra/playback/` | SQLite persistence, M3U/XMLTV parsing, Xtream HTTP calls, VLC runtime setup and platform video embedding. |
| UI controllers | `ui/controllers/` | Qt signals, background playlist/EPG workers, stale-result suppression, controller-to-service orchestration. |
| UI widgets/windows | `ui/windows/`, `ui/widgets/`, `ui/dialogs/`, `ui/styles/` | Main window, panels, player widget, playlist dialogs, channel list model/delegate, notifications, themes, and user interaction. |

## Runtime Data Flow

1. `app/main.py` creates `SQLiteConnection`, repositories, services, controllers, and `MainWindow`.
2. `MainWindow` connects Qt signals from menus, panels, controllers, dialogs, and player controls.
3. Playlist and EPG loads are started through `PlaylistController` and `EPGController`.
4. Controllers create `BackgroundTask` instances on `QThreadPool` and call service methods with progress and cancellation callbacks.
5. Services validate inputs, call parsers/providers/repositories, and return domain models.
6. Controllers emit success/error/progress signals back to `MainWindow`.
7. `MainWindow` updates the left panel, right panel, status chips, loading overlay, favorites, history, and persisted settings.

## Playlist Sources

The current source types are:

- `PlaylistSourceType.FILE` - local M3U/M3U8 file.
- `PlaylistSourceType.URL` - HTTP(S) M3U/M3U8 URL.
- `PlaylistSourceType.XTREAM` - Xtream-compatible source using server URL, username, password, and output format.

`PlaylistReference.source_identity` is the stable stored identity for a playlist source. File sources normalize to absolute paths, URL sources use the trimmed URL, and Xtream sources use normalized server URL plus username/output. Channel identity is source-aware through `Channel.identity_key()`, which returns `(url, playlist_path)`.

URL playlist downloads (`PlaylistService._download_with_retries`) make up to three attempts with a short exponential backoff (0.5 s, then 1 s). Timeouts, connection errors, 5xx responses, and 408/429 are retried; other 4xx responses fail immediately. Cancellation is checked before and after each backoff wait.

The playlist manager's **Test Source** probe runs as a cooperatively cancellable background task: closing the dialog or starting another probe cancels it, and late results are dropped instead of being applied to a row.

Loading keeps the current list and playback until the new source has loaded; a failed or cancelled load leaves them in place. The Playlist Manager saves on every way of closing. If the active source's connection was edited, its old list is replaced by a reload, or dropped if that fails. Removing a source deletes its favorites and history. After an M3U load, saved favorites and history whose stream URL changed move to the one channel with the same name and group (`infra/db/source_data.py`); no row is deleted or merged. A row in the way of such a move, whose own name is no longer listed at its URL, is parked: only its URL gains an `#unlisted` fragment, so it plays nothing until its name is listed once again. Xtream stream URLs are rebuilt from the account instead.

## EPG Flow

EPG sources are XMLTV files or URLs. URL loads download to a temporary XML/XML.GZ file, then reuse the file parser. Parsed programs are stored in SQLite (`epg_data`) and kept in memory for the active session. `EPGService` answers lookups from memory for channels loaded this session and otherwise falls back to `EPGRepository`, so a guide loaded in an earlier run is still shown after restart. `EPGRepository.save_all` fills a staging table and then swaps it in, recording the guide's owner with it; cancellation is checked between steps, and a cancelled or failed load drops the staging table and keeps the previous cache. Manual file/URL guides are never re-downloaded automatically; only an explicit load or **Refresh Last Source** reloads them.

Source guides: after a playlist finishes rendering, `MainWindow._auto_load_provider_guide` loads the source's own guide unless a manual `last_epg_path`/`last_epg_url` is set: for M3U the first HTTP(S) `url-tvg` address, for Xtream `XtreamCredentials.epg_url()` (`<server>/xmltv.php?username=...&password=...`). That URL carries the password, so the controller reports the source identity as `last_loaded_source`, and settings store only `last_epg_xtream_identity` (never the URL). On a playlist load, the guide is not downloaded again while the same source's cache is under 12 hours old (`last_epg_loaded_at`); there is no background timer. **Refresh Last Source** (when no manual guide is set) and **Load guide** with an empty field also fall back to the active source's own guide, without the freshness check.

Addresses a source offers (logos, guides) follow `core/address_rule.py`: a source on a public host may not make the app contact private or local addresses, except its own host, on any redirect hop. Local playlist files and sources on private addresses are not restricted, only local playlists may name local logo files (never network shares), and typed addresses are not checked. DNS rebinding is not covered (no address pinning).

Program times are normalized to timezone-aware UTC datetimes. UI display converts times to the local timezone when rendering channel rows.

- `EPGParser` streams the file with `ET.iterparse` and clears each `<programme>` element once it is consumed, so parser memory stays flat for large guides. The root must be `tv` (checked on the first element). Malformed XML is only detected when the stream reaches it. Python's garbage collector is paused during the parse and restored afterwards.

- Programmes that share a channel and start time (whole-second UTC) resolve "last wins": `EPGParser` replaces the earlier entry and adds a `duplicate_programme` parse warning, and `EPGRepository` saves with `INSERT OR REPLACE`.
- Malformed XML (and other `ValueError` parse failures) from `EPGParser` is converted by `EPGService` into a `ParsingError`. The underlying parser error (logged and chained as the cause) includes the line and column; the `ParsingError` shown to the user names only the file.
- URL downloads are size- and time-bounded (see Download Limits). Gzip EPGs are decompressed through `_LimitedReader` in `infra/parsers/epg_parser.py`, which fails once decompressed data exceeds `MAX_EPG_DECOMPRESSED_BYTES`.
- XML entity attacks are rejected without `defusedxml`. expat 2.4.1 and newer stops entity-expansion bombs (billion laughs, quadratic blowup) with its input-amplification limit, and ElementTree never resolves external entities, so XXE payloads fail as undefined entities. `EPGParser` refuses to parse on older expat. `tests/test_epg_and_settings_robustness.py` covers all three payloads and the version guard. defusedxml was measured and rejected: it switches to the pure-Python ElementTree parser and made a 40 MB guide parse about 22% slower.

## Channel Logos

`ChannelLogoProvider` (`ui/widgets/logo_provider.py`) loads logos for the visible rows only, with Qt's `QNetworkAccessManager` (at most 8 at once, 10 s transfer timeout, 30 s overall, 2 MB, 5 redirects). Only raster formats up to 3072x3072 pixels are decoded. A letter tile is shown while loading or on failure; failures are retried later. Pixmaps are cached in memory only (500 entries).

This is the one network path that runs in the widget layer instead of a service; it has its own limits rather than `core/limits.py`.

## Download Limits

Remote playlist, Xtream, and EPG downloads stream through `read_bounded` in `core/bounded_download.py`, using the constants in `core/limits.py` (`MAX_PLAYLIST_DOWNLOAD_BYTES`, `MAX_EPG_DOWNLOAD_BYTES`, `MAX_XTREAM_RESPONSE_BYTES`, and per-source `*_DOWNLOAD_DEADLINE_SECONDS`). Exceeding a download budget raises `DownloadLimitError` (a `NetworkError` subclass) without the URL in the message, and `PlaylistService` does not retry it. The separate `MAX_EPG_DECOMPRESSED_BYTES` gzip limit is enforced by `_LimitedReader` and surfaces as a `ParsingError`. All playlist, EPG, and Xtream requests send `USER_AGENT` from `core/bounded_download.py`; some providers answer 403 to the default `python-requests` User-Agent.

- The byte budgets (declared `Content-Length` and bytes actually read) are the hard memory guard.
- The wall-clock deadline is best-effort: it is checked between chunks, so a server that trickles data can overrun it. Each socket read is still bounded by the request timeout.

## Persistence Model

The default database path is:

```text
~/.simple_iptv/database.db
```

`SQLiteConnection` initializes and migrates tables at startup. Startup fails fast if database initialization fails. Each legacy-table migration (playlists, favorites) runs in one explicit transaction, so a failure rolls back to the legacy shape and the migration is retried on the next start. Every connection applies the same per-connection PRAGMAs (`synchronous`, `cache_size`, `temp_store`) and an explicit busy timeout; `journal_mode=WAL` is set once at initialization.

Main tables:

- `settings` - string key/value settings, including legacy compatibility keys.
- `playlists` - saved playlist references, source identity, Xtream credentials, channel count, last status, and last error.
- `favorites` - source-aware favorites keyed by URL and playlist path.
- `recent_channels` - recent playback history keyed by URL and playlist path, pruned to the newest 200 entries on each write.
- `epg_data` - cached EPG programs by channel ID and start time.

SQLite uses WAL mode, `synchronous=NORMAL`, a small cache, and memory temp store.

## State Management

- Persistent app settings are represented by `core.models.Settings` and handled by `SettingsService`.
- The active playlist lives in `PlaylistService.current_playlist`.
- Current UI selections and controls live in `MainWindow` and child widgets, with selected values written back through `SettingsController`.
- Favorites and history are persisted immediately through their repositories.
- Playlist/EPG background task state is owned by the corresponding controller. Stale task results are ignored when a newer load starts.

There is no global state management library.

## Playback Boundary

`infra/playback/vlc_backend.py` initializes the native VLC runtime and creates media players. `ui/widgets/player_widget.py` owns the playback UI state, reconnect timer, media event handler, and platform-specific video output binding.

Platform embedding behavior:

- Windows: `set_hwnd`
- Linux: `set_xwindow`
- macOS: `set_nsobject`

`set_xwindow` only works with an X11 window id, so on Linux it is called only when the Qt platform is `xcb`. On Wayland sessions with XWayland (`DISPLAY` set), `app/main.py` requests `QT_QPA_PLATFORM=xcb;wayland` before creating `QApplication` unless the variable is already set. VLC renders into a dedicated, childless native `VideoSurface` that Qt never paints; status text lives on a separate message page, and `PlayerWidget` switches to the video page only once VLC reports a video output (`MediaPlayerVout`). `bind_video_output` takes the Qt platform name and returns `(embedded, message)`; when embedding is impossible, `PlayerWidget.play()` refuses with an error state instead of letting VLC open a detached window.

Reliability: a watchdog treats a stream that does not start (15 s) or stops decoding (12 s) as failed; an ended or failed stream is reconnected up to five times with exponential delays. Starts in quick succession are debounced so zapping opens only the first and last channel. In fullscreen, mute, play, zapping and volume keys are forwarded to the main window.

Shutdown: `MainWindow.closeEvent` reads the settings to keep, calls `PlayerWidget.shutdown`, cancels playlist and EPG loading, saves those settings, and then waits up to 2 seconds (`wait_for_background_tasks`) for background tasks. Loads run on private thread pools; the wait covers those and the global pool. `PlayerWidget.shutdown` is idempotent: it stops the reconnect timer, stops the VLC player, leaves fullscreen and hides/schedules deletion of the fullscreen window, then releases the VLC player. VLC errors during shutdown are logged by exception type only. Close can therefore wait briefly if a background task is still inside a blocking download or backoff wait; an in-flight HTTP request is not aborted.

## Error Handling

Domain errors live in `core/errors.py`:

- `ValidationError`
- `NetworkError`
- `ParsingError`
- `RepositoryError`

Startup errors are logged and shown as critical dialogs before the app exits. Runtime controller errors are emitted as Qt signals and shown in the UI through notifications/status messaging. Parser warnings are non-fatal and are stored on parsed playlists or EPG controller state.

## Security And Privacy

The app is local-first and has no server-side auth boundary. The main sensitive data is Xtream credentials:

- Passwords are stored in the local SQLite database for source reloads.
- Settings store the active playlist by `PlaylistReference.source_identity` (`xtream::<server>::<user>::<output>`), which omits the password. `last_channel_url` stores the last played stream URL as-is; for Xtream that path contains the password, like the `playlists` table.
- Xtream logging is designed to redact passwords and avoid logging raw credential URLs.
- `app/main.py` installs `RedactingFormatter` (`core/redaction.py`) on both the console and rotating file log handlers. It applies `redact_text` to the whole formatted record, including chained tracebacks. It masks password, token and key query values, userinfo passwords and Xtream-style `/live|movie|series|playlist/<user>/<password>/` paths. Other path secrets are not recognised, so call sites must still not log channel URLs.
- On POSIX, `SQLiteConnection` creates the data directory with mode 0700 and sets `database.db` (and `-wal`/`-shm` files when present) to 0600. The directory is chmod-ed only for the default `~/.simple_iptv` location, not for a caller-supplied parent. Failures to set modes are logged as warnings. The database is not encrypted, and no modes are changed on Windows.
- Playlist and EPG URLs are passed through `core/redaction.py` (`redact_url`, `redact_text`, `redact_identity`) before they reach logs or error messages. Xtream stream URLs carry credentials in the path (`/live/<user>/<password>/<id>`), so do not log channel URLs.

Do not add logging that prints raw Xtream passwords, full authenticated URLs, or local database contents.

## Important Decisions

- Keep domain/service code independent from PyQt imports where practical.
- Keep UI-only concerns in `ui/`, not in repositories or parsers.
- Preserve source-aware channel identity for favorites and history.
- Preserve `QListView` plus `QAbstractListModel` channel virtualization for large playlists.
- Keep external source loading behind services/controllers rather than calling HTTP/parsers directly from widgets.

## Architecture Risks

- HTTP requests still rely on blocking `requests` calls. They run in background tasks, but cancellation cannot forcibly stop an in-flight request.
- SQLite schema migrations are embedded in startup code rather than external migration files.
- Xtream-compatible providers vary in response shape and transport behavior.
- VLC embedding is platform-sensitive and may behave differently under Linux Wayland, macOS, and Windows setups. On Linux, playback needs the `xcb` Qt platform (XWayland on Wayland) and is refused otherwise.
- The address rule does not pin DNS results.
- Tests cover important seams, but there is no full app-level integration suite. CI runs pytest (Python 3.12 and 3.14, offscreen Qt), ruff, and blocking mypy (error-count ratchet at 0) on pull requests and pushes to `main`.
