# Chords

Find the chords of any song and practise along with it. Drop an audio file, paste a YouTube link or let
Chords listen to what your desktop plays: it finds the key, the tempo and the chords, and shows them as a
synced sheet with guitar, piano and bass diagrams. Practice plays the song under scrolling lanes for the
chords, the beat, the solos and the notation, slower if you like, with an audible count-in and A–B loop. A
**Tuner** for guitar, violin, bass and ukulele (with Chromatic mode) and a **Rhythm** page with 14 grooves
and 10 percussion kits help you get ready. **Ask AI** answers with the agent or model server you pick. Every
song stays in your library.

Chords is an Omarchy plugin: a guitar icon in the bar opens a normal app window. It is a Python port of
[Maprisma Chords](https://github.com/maprisma/chords) 1.7.0 with the same features, and it runs on the Python,
GTK 4 and GStreamer that come with Omarchy, so `omarchy plugin add` is all it needs.

![Chords: Sheet, Practice, Library, Tuner, Rhythm and Ask AI](preview.png)

## Install

```sh
omarchy plugin add https://github.com/uBruckhaus/omarchy-chords.git --enable
```

A guitar icon appears in the bar. Click it to open or hide the Chords window. The Library asks once whether
Chords should also show up in the app launcher; only **Add** writes its two files (see *Privacy and data*).

## Remove

```sh
omarchy plugin remove ubruckhaus.chords
```

If you added the launcher entry, switch off **Settings › Window › Show in the app launcher** before removing
it, so Chords deletes its launcher entry and icon itself; otherwise delete
`~/.local/share/applications/org.omarchy.chords.desktop` and
`~/.local/share/icons/hicolor/scalable/apps/org.omarchy.chords.svg` by hand (launchers hide the entry anyway
once the plugin folder is gone). Your songs, settings and exports stay where they are (folders in
*Privacy and data*); delete them too if you no longer want them.

## What it does

- **Bring a song in:** drop an audio file (WAV, FLAC, MP3, OGG, Opus, AAC, M4A) or a YouTube link onto the
  window, choose one with **Open audio file…** (**Ctrl+O**), paste one with **Ctrl+V**, or use "Open with
  Chords" on an audio file in the file manager. **Listen** records what your desktop plays and stops by
  itself after 10 seconds of silence. You can also paste a chord sheet (**Paste chords…**: ChordPro, or
  chords above the words), **Ask AI** for a song by title and artist, or click **Load starter song** in an empty Library to try an acoustic 4-chord progression right away.
- **Sheet:** key and tempo, guitar, piano and bass diagrams, and the chords bar by bar or above the words.
  - **Easy** picks a capo so that only open chords are left.
  - **Capo** and **Transpose** change the shapes or the key; **Reduce chords** and **Main chords only**
    simplify the sheet.
  - **½× / 2×** fixes a tempo that was heard at half or double speed.
  - **Edit** the sheet as ChordPro with a live preview.
  - **Hear this chord:** click any chord to open its fingering preview and click the speaker icon to strum
    the displayed voicing (respecting capo, transpose, Open/Barre voicing, piano/bass chord tones and A4).
  - **Auto-scroll:** hands-free scrolling down the sheet (`Slow`, `Medium`, `Fast`), stopping automatically on
    manual scroll, Esc or leaving the page.
  - **Export PDF** (A4 or Letter) saves the sheet together with a ChordPro file; **Export notes PDF…**
    writes the notation and tab of one instrument (the lead line, a guitar part).
- **Practice:**
  - The recording plays under scrolling lanes for chords, **Guitar Griffe** (beat-synchronized guitar fingering cards alongside Notation, with sticky active grip, sustain rail, anticipation bar, Open/Barre voicing switcher, Capo badge & nut tint, and left-handed mirror toggle), solos per instrument, notation, bass and drums,
    or as one **Big chord** view.
  - The current chord shows as a big diagram, and the next one shows the beats left until the change.
  - Beat dots and the strumming pattern show under the chord.
  - Speed from 50 to 100 % in 5 % steps (presets 50, 75 and 100 %); the pitch stays the same. With
    **Settings › Practice and export › Practice speed range** set to **40–120 % (wide)** it goes from 40
    to 120 % (presets 40, 50, 75, 100 and 120 %): slower for hard passages, faster to push yourself. Back
    on 50–100 %, a speed outside it plays at 50 or 100 %; the song keeps its own speed for the wide range.
  - **A–B loop** (button, **L**, or Shift+drag across the lanes), previous / next phrase, an optional
    audible woodblock count-in, and per-instrument mutes.
  - Keys: Space plays and pauses, ← / → go a chord back or on, [ / ] (or − / +) slower and faster, L sets
    the loop, R or Home restarts, P / N jump to the previous / next phrase.
  - **Beat lane** (on, right under Chords): bar numbers, Beat 1, the beats and the `&` off-beats, the BPM
    and a "What is a beat?" explanation. **Hide sidebar** gives the lanes the whole width.
- **Time signature:** the analysis finds 2/4, 3/4, 4/4, 5/4, 6/8, 7/4 and 7/8 (Take Five is 5/4, a waltz
  3/4). The `4/4 ▾` on the Sheet and in the Beat lane changes it for a song; notation and the Notes PDF follow.
- **Tuner** (no song needed): Guitar, Violin, Bass (4 or 5 strings) and Ukulele (Standard GCEA + Low-G) on an
  animated headstock, with a cents gauge, "Tuned ✓" per string, tunings such as Drop D, Open G, DADGAD, Cross A
  or Half-step down, A4 from 430 to 450 Hz, Auto, Chromatic (28–1400 Hz) or manual string, and a reference tone
  per string. It listens to your microphone only after you press **Listen (Mic)** (or Space) on the Tuner page,
  and stops when you press it again, leave the page or hide the window.
- **Rhythm:** practise strumming and timing on their own. 14 grooves (Rock, Folk, Blues Shuffle, Take Five
  5/4, Waltz 3/4, 6/8, Reggae, Bossa Nova, Funk 16ths, 7/8 …) played with one of 10 percussion kits
  (Acoustic, Cajón, Latin, Jazz Brushes, 808, Woodblock, Tabla, Djembe, Darbuka, Taiko) and guitar
  strums on the song's chords. Swing, count-in, a Speed Trainer that raises the tempo, Tap Tempo (T), a
  step sequencer, and **Extract rhythm** from any song. Your presets are in **Library › Rhythms**; Ask AI
  can suggest one.
- **Library:** every import is kept with its audio and analysis. It has search, favourites, tags, sort,
  rename, find the chords again, remove the audio but keep the sheet, and delete with Undo.
  - **Artist, Style, Category:** three drop-downs (All, or one value with its number of songs) narrow the
    list together with the search and the chips; the choice is remembered.
  - **Group by** Artist, Style or Category puts the songs into group cards (A–Z, categories in your own
    order, "No artist / No style / No category" last). Click a card's header to fold it; folded cards stay
    folded. A card with more than 8 songs scrolls on its own, so a big library stays easy to move through.
  - **Style…** (a song's ⋮ menu): one of 20 styles (Rock, Folk, Soul / R&B, Children’s songs …) or your own
    text. An imported audio file brings its genre tag along (e.g. "Hard Rock" becomes Rock), and Ask AI
    suggests a style for the songs it writes out.
  - **Categories…** (⋮ menu): put a song into your own categories (campfire, wedding, to learn …; a song can
    be in several). **Manage categories…** (last entry of the Category drop-down) adds, renames, colours,
    reorders and deletes them; deleting asks first and says how many songs lose it.
  - The library folder works in Maprisma Chords too: styles and categories are stored the same way
    (`entry.json` `"style"` / `"categories"`, `categories.json` next to the songs).
- **Settings:** language (8), appearance, corners, app skin, F12 screenshots, the app-launcher entry,
  left-handed diagrams, note names (C D E, Do Re Mi, German H), practice speed range (50–100 % or 40–120 %),
  default speed, count-in, the Beat timeline, timeline tooltips and interval, note capture, paper size,
  maximum import length, keep a copy of dropped audio, and AI.
- **Keys:** Ctrl+1 … Ctrl+8 open the pages (Library, Sheet, Practice, Tuner, Rhythm, Ask AI, Help,
  Settings), Ctrl+O opens a file, Ctrl+? shows every shortcut, Ctrl+W hides the window, Esc goes back. The
  sidebar can be reached with Tab and turns into an icon rail in a narrow window.

The bar icon opens and hides the window; right-click opens Practice of the last song, middle-click opens
Settings. The icon turns green while a song plays or Listen records, and takes the accent colour while an
import finds the chords. An import that ends while the window is hidden sends a desktop notification.

## Screenshots

Real pages of Chords 1.4.2, with a synthetic demo song and public-domain songs made for these pictures.

| Sheet | Practice |
|---|---|
| ![Sheet: key, tempo, time signature, chord diagrams and the chords bar by bar](docs/screenshots/sheet.png) | ![Practice: big chord, next chord ring, chord, beat, solo and notation lanes](docs/screenshots/practice.png) |
| **Tuner** | **Rhythm** |
| ![Tuner: ukulele headstock in Chromatic mode, cents gauge and the strings of the chosen tuning](docs/screenshots/tuner.png) | ![Rhythm: groove wheel, strumming hand and step sequencer](docs/screenshots/rhythm.png) |
| **Library** | **Notes PDF** |
| ![Library: import field, filters and the Songs / Rhythms switch](docs/screenshots/library.png) | ![Notes PDF: notation and tab of the guitar part](docs/screenshots/notes-pdf.png) |
| **Ask AI** | |
| ![Ask AI: Helper drop-down, token hint and question categories](docs/screenshots/askai.png) | |

## Requirements

Everything comes with Omarchy; nothing is installed by the plugin.

- `python` 3, `python-gobject`, `python-cairo`, `gtk4`
- GStreamer with `gst-plugins-base`, `gst-plugins-good` (playback filters, WAV/FLAC/M4A, Listen and the
  Tuner through PulseAudio), `gst-libav` (AAC for YouTube and M4A) and `gst-plugin-pipewire` (Listen and the
  Tuner through PipeWire)
- `libnotify` (`notify-send`) and `xdg-utils` (`xdg-open`)
- Optional: `python-onnxruntime-cpu` (with `python-numpy`) for the neural instrument detection; without it
  a built-in classifier is used. Optional: any AI agent or model server for Ask AI (see below).

## How it works

| Part | Where | Notes |
|---|---|---|
| Window | `chords_app.py`, `ui/` | GTK 4, a normal tiling window (`org.omarchy.chords`), follows the Omarchy theme live |
| Core | `chords/` | standard library only: music theory, shapes, ChordPro, simplifier, tab, library, settings, i18n, Ask AI |
| Engine | `engine/` | a separate process (`python3 -I engine/main.py`) that speaks Maprisma Chords' JSON-lines engine protocol |
| Analysis | `engine/analysis/` | pure Python: tuning, chroma, beats, key, chords (Viterbi), melody and solo sections, bass and drums |

- **Audio:** decoding, playback with pitch-kept slow-down (`scaletempo`) and Listen (`pipewiresrc` on
  the default output's monitor, else `pulsesrc`) use GStreamer.
- **YouTube:** the client is our own Innertube port, using Python's `http.client`. No ffmpeg, yt-dlp or
  other program is used.

### Where it differs from Maprisma Chords

- **Instrument detection:** Maprisma Chords recognises instruments with a neural network (EfficientAT,
  ONNX). When `python-onnxruntime-cpu` is installed, the engine runs the same model; without it a hand-made
  timbre classifier takes its place, with the same labels, and tells instruments apart less reliably on
  dense band recordings. Settings › About says which one runs.
- **Muting an instrument:** this filters it live (EQ and panning) instead of rendering a separate muted copy.
- **Ask AI:** it uses an AI agent that is already signed in (Claude Code, Codex, pi and the others listed
  under *Maintainer notes*) or a model server on a loopback port (llama-server, LM Studio, Ollama). It is
  **automatic**: on as soon as one of them is ready, until you switch it off in Settings › AI (your choice is
  kept). Settings › AI lists what was found, with what each helper may do, and lets you pick one; the Ask AI
  page has the same choice as a **Helper** drop-down (Automatic, each ready helper) with a Refresh button.
  Automatic takes the first ready one in this order: signed-in agents, then llama-server and LM Studio, then
  Ollama; both lists show that order.
  - Nothing is sent to an AI without a click: Enter in the Library's quick-add field only searches your
    library; the **Ask AI** button asks.
  - **Every place that sends says where it goes, before you click** (since 1.4.10; pinned on Ask AI and
    click-bound everywhere since 1.4.11): the Ask AI page (pinned outside the scroll view so it never
    scrolls away from Ask, Enter, or the song-context actions), the Sheet's Ask AI menu (tips, chord check)
    and the Library's quick-add field name the helper — for a model server also its address, e.g.
    "llama-server · gemma at 127.0.0.1:8080" — and always show: "*Helper* may pass your question on to
    other services (for example a cloud model); Chords cannot check this." This line can not be closed, and
    every send click is bound synchronously to the exact helper ID that was rendered in that notice. Chords
    makes **no promise that a question stays on this computer**, for any helper: a program listening on a
    loopback port can itself forward what it gets.
  - **What goes along from the open song is listed too** (since 1.4.14). A coach question on the Ask AI
    page adds the open song's details to the question; the notice lists the ones that will be sent (for
    example "Sent along from the open song: title, artist, key, tempo, chords."), and the send carries only
    the fields that notice listed, taken at the click, and only for the song the notice was drawn for:
    if another song was opened in the meantime, nothing from either song is sent. Without an open song, only the question, topic and
    instrument are sent. The Sheet's Ask AI menu and the Ask AI page's current-song card say that their two buttons send the song's chords, key and
    tempo (tips also the capo, the chord check also when each chord is played), never its title or artist.
    Looking up a song sends only the title and artist you typed.
  - The Ask AI page also has a token hint about costs only (an agent's tokens or plan; llama-server and
    LM Studio use no API tokens of an online service); it can be closed or switched off.
  - Models Ollama reports as cloud ones (for example `gpt-oss:120b-cloud`) are skipped (left out of the list
    or listed as not ready); that is a best-effort filter, not a promise.
  - A question to a model server asks for the answer's JSON shape directly (structured output at
    temperature 0). A server or model that can not do that gives an error; Chords does not ask again without it.
  - It gives chords and the song's structure only, never lyrics.
  - Nothing changes until you press Apply.
- **Speed:** analysis is pure Python. A 4-minute song takes about 35 s on a desktop Ryzen; 60 s of audio
  takes about 10 s.

## Privacy and data

Chords' files are private to your user (folders 0700, files 0600), except the launcher entry and its icon,
which launchers must be able to read (0644). What leaves the computer is listed below the table.

| What | Where |
|---|---|
| Settings | `~/.config/omarchy/chords/settings.json` |
| Song library (same per-song files as Maprisma Chords; your categories in `categories.json`; a song's time signature in its `practice.json`) | `~/.local/share/omarchy-chords/library/` |
| Rhythm presets you save, extract or import (one `<id>.json` each, same format as Maprisma Chords; `_favourites.json`; deleted ones in `.trash/` until Undo is gone) | `~/.local/share/omarchy-chords/rhythms/` |
| PDF, ChordPro and rhythm exports (only when you export; Library › Rhythms › Export JSON writes `<name>.rhythm.json` here) | `~/Documents/Chords/` |
| A rhythm preset exported from the Rhythm page (only when you export; the file chooser asks where) | the file you choose |
| F12 screenshots and notes (Settings › Window › F12 saves a screenshot) | `~/Pictures/Chords/` |
| App-launcher entry and its icon (only after **Add** on the Library's one-time question, or Settings › Window › Show in the app launcher) | `~/.local/share/applications/org.omarchy.chords.desktop`, `~/.local/share/icons/hicolor/scalable/apps/org.omarchy.chords.svg` |
| One line per Ask AI question (time, task, helper, tokens, a short result), shared with the author's other plugins | `~/.local/state/omarchy-plugin-ai/runs.json` |
| The window's PID, the bar icon's status and a one-shot request file | `$XDG_RUNTIME_DIR` (`chords.pid`, `chords.lock`, `chords-request`, `chords-status.json`) |

The launcher entry is opt-in: the Library asks once ("Show Chords in the app launcher?"), and nothing is
written before you press **Add** (**Not now** writes nothing). The entry and icon are marked "Managed by
ubruckhaus.chords". Switching the setting off removes them; a file of the same name that Chords did not write
is never replaced or removed.

What leaves the computer: a YouTube link you import is fetched from YouTube, and YouTube is searched for
videos of a song only when you press **Search YouTube** (or **Retry**) on its videos card; a rhythm-pack link you type into Web Packs & Import (Rhythm page or
Library › Rhythms) is downloaded (see *Maintainer notes*). The microphone is used only while the Tuner
listens (after **Listen (Mic)**), and only for the pitch shown there; nothing is recorded or stored. When you
press Ask AI, your question goes to the helper you chose, named with its address before you click; any
helper may pass it on to other services (an agent to its provider, a model server or a program on its port
to a cloud model), which Chords cannot check; when the chosen
helper is not available, Ask AI stops with "… is not available" and never switches to another helper by
itself, and a question only goes to the helper the window shows (if another one became the first ready
helper since, nothing is sent and the window says so). There is no telemetry.

YouTube downloads are for personal practice with songs you are allowed to listen to. When YouTube changes
something and a download stops working, start the video in the browser and use **Listen**.

## Maintainer notes

What Chords does beyond its own folder, file → function, what starts it, and how it is limited. It never asks
for root or administrator rights, installs no packages, systemd units or autostart entries, and ships no
executable binaries.

- **Files outside the plugin folder** (the table above). Private files are written atomically (a temp file
  made with `O_EXCL|O_NOFOLLOW` in the same folder, then renamed) into folders that must be this user's own
  and not links.
  - `ui/launcher_entry.py` → `sync()`, run by `ui/app.py` → `ChordsApp.sync_launcher_entry()` on a worker
    thread, **opt-in, asked once**: setting `launcher_entry` is `null` until the user answers the Library's
    card "Show Chords in the app launcher?" (`ui/library_page.py`); nothing is written before **Add**
    (`true`), **Not now** stores `false` and writes nothing. With `true` it runs at start and when the
    switch changes; with `null` or `false` nothing is written at start. (A marked entry left by an earlier
    build that wrote it unasked counts as agreed: the setting becomes `true`, the file is not rewritten.)
    It writes or removes only `~/.local/share/applications/org.omarchy.chords.desktop` and
    `~/.local/share/icons/hicolor/scalable/apps/org.omarchy.chords.svg`. A file there is rewritten or
    removed only when it is a regular file (no link, at most 256 KiB) carrying the marker
    "Managed by ubruckhaus.chords"; any other file of that name is left alone. The entry's `Exec` and
    `TryExec` name this plugin's `chords-toggle` (quoted and escaped per the desktop-entry spec; a path with a
    line break is refused). Off (removed) with Settings › Window › Show in the app launcher.
  - Exports (`ui/model.py` → `export_writer()`, `export_notes_writer()`; `export()`, `export_notes()` for
    direct calls) only on **Export PDF** / **Export notes PDF…**. The content is built on the GTK loop; the
    folder checks and writes (the rhythm exports below too) run in `ui/export_worker.py` →
    `write_off_loop()`, a pool of its own with at most 2 threads, so a hung export folder never blocks other
    background work; while 2 exports are still being written, another one is refused with a notice instead
    of queueing. The files are
    new 0600 files (`O_EXCL|O_NOFOLLOW`, numbered " (2)" …), never over an existing file or through a link,
    into `~/Documents/Chords/` (`chords/files.py` → `open_export_folder()`, `write_new_private_at()`): the
    folder is made 0700 only when missing, an existing one is never chmod'ed but opened with
    `O_DIRECTORY|O_NOFOLLOW` and refused when it is a link, not yours, or group/world-writable; the files are
    created relative to that open folder, and a PDF whose `.cho` could not be written is removed again only
    when it is still the same file (device and inode); F12
    (`screenshots.py`) only on the key, switchable off.
  - Rhythm exports, only on a click: `ui/library_page.py` → `export_rhythm()` (Library › Rhythms ›
    Export JSON) writes a new 0600 `<name>.rhythm.json` into `~/Documents/Chords/` (same folder checks, numbered
    " (2)" …, never over an existing file or through a link); `ui/rhythm_page.py` → `export_to_path()`
    (Rhythm › Export) writes the file the desktop's file chooser returned (it asked about replacing): an
    existing entry must be this user's own regular file with one link, and the new content goes to a 0600
    temp file next to it that is renamed over it (never written in place).
  - Rhythm presets (`chords/rhythm.py` → `RhythmLibrary`): `<id>.json`, `_favourites.json` and `.trash/` in
    the private rhythms folder, on Save As, Extract rhythm, imports, favourites and deletes.
- **Network:** YouTube in the engine process, and one user-typed rhythm-pack link in the window process.
  No other host is contacted.
- **YouTube** (engine process, `engine/youtube.py`):
  - `download_with_limit()`, when you import a YouTube link (paste, drop, the link field, a suggested
    video): an Innertube `player` request to `https://www.youtube.com`, for one client a visitor id from
    `https://music.youtube.com/`, then the audio-only m4a stream from `*.googlevideo.com`.
  - `search()`: YouTube's search API, only on a click on the videos card (`ui/suggested_videos.py`:
    **Search YouTube**, **Retry** or its refresh icon, each saying that it searches YouTube online), never
    by itself (not while Ask AI writes out a song, not when such a song is opened); the query is the song's title and artist (at most 200 characters), and only video ids, titles, channels and lengths
    are kept.
  - Limits: HTTPS only, the system's certificate check, only `youtube.com`, `*.youtube.com` and
    `*.googlevideo.com` (every redirect is checked, at most 5, never to another host), connect 15 s and
    30–60 s per read, a cancel that closes the socket, API answers at most 8 MiB, the audio at most 250 MB and
    the import length limit (Settings). Links open in your browser only when you click them (XDG portal
    `OpenURI`, else `xdg-open`, `https`/`http` only).
- **Rhythm-pack URL import** (window process, `chords/rhythm.py` → `fetch_rhythm_presets_from_url()`, started
  by `ui/rhythm_page.py` → `_WebRhythmPacksDialog.start_download()` on a worker thread; the dialog opens from
  the Rhythm page and from Library › Rhythms): only when you type or paste an `https://` link into Web Packs &
  Import and press **Download**. HTTPS only (no `http`, `file` or user-info in the link; at most 2048
  printable ASCII characters, no spaces or control characters, also after each redirect), the system's
  certificate check with the host name (SNI). The host's addresses are resolved first (bounded by the
  deadline) and any address that is not public is refused: `is_global` must hold, and loopback, private,
  link-local, multicast, reserved, documentation (incl. `3fff::/20`), NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`),
  6to4 (incl. the `192.88.99.0/24` relay), Teredo and the IETF protocol block `2001::/23` are refused (an IPv4-mapped address is judged by its IPv4 part; an answer that is no address
  refuses the host). The connection then goes to that checked address (no DNS rebinding), the same for each
  redirect (at most 3). DNS lookups run on a thread each and are bounded for the whole window (every dialog
  and download together): at most 2 at once (`MAX_RHYTHM_DNS_LOOKUPS`), a lookup that timed out keeps its
  place until its thread has really ended, and a download that finds no free place fails at once. One 15 s deadline covers DNS, connect, TLS handshake, request, status line, headers
  and body: before every read the socket's timeout is set to the time left, and at the deadline a watchdog
  shuts the connection down whatever call is blocking (also inside a TLS handshake or a TLS record), so a
  server sending one byte at a time still ends at 15 s. Port 0 and a repeated Transfer-Encoding or
  Content-Encoding are refused. Headers (and chunked trailers) at most 64 KiB, the body at most 512 KiB,
  aborted at once. The request accepts `gzip`; a gzip answer is inflated as a stream and refused as soon as
  the inflated data passes 512 KiB (also a truncated or corrupt stream or trailing data); any other
  Content-Encoding is refused. The
  answer is data: strict JSON schema check, at most 100 presets, names and texts clipped, then saved into
  the rhythms folder off the window's main loop. The four starter packs are built
  in and download nothing; the same packs are also at `https://maprisma.com/chords/rhythms/` for both apps.
- **Microphone** (engine process, `engine/tuner.py`): `pipewiresrc` on the default *source* (else `pulsesrc`),
  mono 48 kHz, only on the Tuner page after **Listen (Mic)** or Space (`ui/model.py` → `start_tuner()` sends
  `tuner_start`; opening the page alone does not). `tuner_stop` goes out when you press it again, leave the
  page, hide or close the window (`stop_tuner_session()` sends it first, before the reference tone stops),
  and also after a start that failed or timed out on the window's side (the engine's stop is idempotent).
  The engine answers `tuner_stop` only once the microphone is closed; until then the tuner stays on and
  busy in the window (`tuner_stopping`). A stop that fails or is not answered within 5 s ends the engine
  process (SIGKILL, `EngineClient.kill_process`), which closes the microphone, before the window shows the
  tuner as off. Only a reaped process counts: if the kill is not confirmed within 2 s, the tuner stays on
  with "Could not stop the microphone: the engine did not exit. Close Chords to end it." (also a notice,
  and a desktop notification while the window is hidden; the bar icon shows "the microphone is on"), no
  new start goes out until a stop is confirmed or the process has really exited, and closing the window
  (close button, Ctrl+W, Esc, the bar icon) quits Chords for real, which ends the engine (quit, TERM, KILL). If
  even that is not confirmed (`EngineClient.dispose_sync` does not reap it within 1 s of the KILL), the window
  leaves the bar icon green with "the microphone is on" (`left_engine` in the status: the engine's pid and
  start time) until that process is gone; a new Chords window carries it over while it runs. Every stop joins the one stop in flight; the engine answers a second `tuner_stop` only once
  the microphone is closed; a tuner setting changed while a stop is pending is stored and never restarts it.
  The samples are only used for YIN pitch detection in memory (about every 45 ms a note, frequency and
  cents go to the window); nothing is recorded, saved or sent.
- **Sound output** (engine process, `engine/tone.py`, `engine/rhythm.py`): reference tones and the rhythm
  player synthesize their sound in Python and play it through GStreamer (`appsrc ! audioconvert !
  audioresample ! autoaudiosink`). No sample files are shipped or loaded; tempo, bars, swing and tone
  length/frequency are clamped (e.g. 240 BPM, 12 beats per bar, tones at most 5 s). The Sheet's chord
  preview (speaker icon) and Practice's count-in clicks use the same one-hit preview (`ui/model.py` →
  `preview_chord_freqs()`, `preview_count_in_click()`; at most 6 frequencies, each 25–2000 Hz), only on a
  click or while Practice counts in.
- **Model servers** (`plugin_ai.py` → `helpers()`, `local_http()`): when the window starts, when the Ask AI
  page or Settings is opened, after a question was stopped because the helper changed or was not available, and on
  Settings › AI › Refresh or the Ask AI page's Refresh button (`ui/ask_ai_page.py` → `_refresh_helpers()`,
  not while a question runs), Chords asks `127.0.0.1` (IPv4 loopback only, never `::1`: the one endpoint the send notice names; since 1.4.15) on ports 8080 (llama-server), 11434 (Ollama) and
  1234 (LM Studio) for their model lists, and sends a question there only when you ask. A port is used only
  when every socket listening on it belongs to you or to a system service (owner from `/proc/net/tcp` and
  `tcp6`); another account's listener makes it unused. Since 1.4.16 (`plugin_ai.py` `9dfab9c`, API 5) the
  owner is also checked on the connection itself: right after `connect()` and before the first byte,
  `check_peer()` reads the server side of exactly this connection (our 4-tuple, ESTABLISHED or SYN_RECV, in
  `/proc/net/tcp(6)`, `accepting_owners()`), so the listener that accepted it must be yours or a system
  service's, also when it replaced the one seen before; otherwise nothing is sent. Plain loopback HTTP without a proxy, one deadline per
  request (1.5 s for a probe) and a 1 MiB reply cap. Models are unloaded again only when one of Chords' own
  questions loaded them.
- **No locality promise; every send names its destination** (1.4.10; `ui/labels.py` → `send_notice()`,
  `helper_destination()`, `helper_forwarding()`; `chords/ai/ask_ai.py` → `helper_destination()` over
  `plugin_ai.destination()`): a same-user listener on a loopback port that answers like llama-server is no
  proof that a model runs here (it can be a proxy to a cloud model), Ollama forwards its cloud models, and
  agents send to their providers. So no text, label or note says a question stays on this computer, and
  nothing is decided by such a test: `is_first_tier_id()` (`llama:` / `lmstudio:`) only orders Automatic
  and picks the token hint's cost wording. Before every send the window shows the destination (the agent's
  name, or the server, model and `127.0.0.1:<port>` taken from the helper id) and the warning "… may pass
  your question on to other services (for example a cloud model); Chords cannot check this.": on the Ask AI
  page pinned outside the scroll view (`ui/ask_ai_page.py` → `self.pinned_bar`, `_fill_send_notice()`,
  never hidden with the token hint and never scrolled away from the send controls), in the Sheet's Ask AI
  menu above "Beginner tips" and "Check the detected chords" (`ui/sheet_page.py` → `_ai_menu()`, filled
  each time it opens) and under the Library's quick-add field (`ui/library_page.py` → `_update_ai_hint()`).
  Every click captures the exact helper ID rendered in that page's notice synchronously before dispatch
  (`shown_helper=`, bound before `spawn(...)` in `ui/model.py`), so a discovery result between render,
  click, and dispatch fails closed (`HelperChanged`, `HelperUnavailable`) and sends nothing without fresh
  confirmation. CLI helpers always receive prompts via stdin, never in process argv (`plugin_ai.py`
  `9dfab9c`, since `1494f0a`; agy as one stream-json user message; Copilot also runs with
  `--deny-tool=read --disable-builtin-mcps`, its note "Shell, file reads and writes, web, memory and its GitHub
  MCP server denied." translated since 1.4.17). Each question is sent once: a failed request (also HTTP 503 while a model loads,
  or HTTP 400 when the server refuses the answer's JSON schema) is an error, never a second request
  (`plugin_ai.py` → `_ask_server()`). With a schema the one request carries structured output at temperature
  0 (Ollama `format: <schema>`, llama-server / LM Studio `response_format: json_schema`, `_server_body()`).
  An Ollama question first reads `GET /api/tags` once and stops without sending when the model is not
  listed or is listed as a cloud one.
- **Ollama cloud models** (`chords/ai/ask_ai.py` → `helper_states()`, `ollama_model_not_cloud()`,
  `AskRunner.run()`), a best-effort filter on top, not a promise: a model Ollama reports as a cloud one is
  left out of the model list (`plugin_ai.py` → `_server_models()`: `remote_host` / `remote_model`, a
  `-cloud` / `:cloud` tag) or listed with `ready=False` and the note "Ollama runs this model in the cloud:
  Chords does not use it.".
  When Chords' own `/api/tags` read fails or gives no model list, every Ollama model is listed as not ready
  ("Ollama's model list could not be checked: Chords does not use its models now.") until the next check. Right before every question to an `ollama:<model>`, Chords asks `POST /api/show` for exactly that
  model and sends only when the answer is HTTP 200 with its `details` and no `remote_*` field and the name
  has no `cloud` part; anything else (also an error, a timeout or a stopped server) stops the question with
  "… is not available" (`OllamaCloudModel`) and nothing is sent. There is no confirmation path for cloud
  models: they are refused. Ollama could still change a model between this check and the send, which is
  why this is a filter, not a promise (the forwarding warning is shown for Ollama like for any helper).
- **Service management** (`plugin_ai.py` → `_start_server()`): when a question needs a model server
  that is not running, `systemctl --user start --no-block llama-server.service` (port 8080), only when that
  user unit exists. Nothing else is started (never `ollama.service`), and a unit is never stopped. Only a
  direct `llama:<model>` question can start it; agents (pi and Hermes included, whatever model they are set
  up with) never start a server. A direct `ollama:<model>` question never starts
  `ollama.service`
  (`_ask_server()` → `_prepare_local(start=False)`): when Ollama is down the question stops with "Ollama is
  not running", and its `/api/show` check needs Ollama running anyway.
- **Subprocesses** (argv lists, never a shell):
  - The engine: `python3 -I engine/main.py` (`ui/core_bridge.py` → `EngineClient.start()`), JSON lines on
    its stdin and stdout (the engine accepts request lines of at most 2 MiB, the window sends at most 64 KiB;
    answers at most 4 MiB a line). It decodes audio with
    GStreamer, records the desktop with `pipewiresrc` / `pulsesrc` only while **Listen** runs, listens to the
    microphone only while the Tuner listens, plays tones and rhythms, and runs the analysis.
  - AI agents (`plugin_ai.py` → `ask()`), only after a click on Ask AI (or Enter in the Ask AI page's question
    field): Claude Code, Codex, Antigravity (`agy`), Cursor, GitHub Copilot, Grok, Hermes, Oh My Pi,
    OpenClaw or pi, whichever is installed and chosen, each in its no-tools or read-only mode (Settings › AI
    shows the mode), in a new empty temporary folder, its own process group, a minimal environment (only its
    own key variables), `prlimit --fsize` 256 MiB, at most 240 s and a 512 KiB answer. Every helper gets
    the question on stdin (agy as one stream-json user message), never as a command-line argument, so other
    accounts on this PC cannot see it in the process list. A song look-up holds the typed title and
    artist; tips and the chord check hold the song's chords, key and tempo (tips also the capo, the check
    also the chord timing); a coach question holds the question and, listed in its notice before the
    click, the open song's title, artist, instruments, key, capo, tempo and chords that are present.
    Never files, paths or audio. The answer is data: it is
    parsed and checked, never run. Whether an agent is signed in is judged by its sign-in file existing or
    its key variable being set; their contents are never read. `mise which <agent>` runs only when a mise
    shim for that agent exists.
  - `notify-send` (title and text without markup or control characters, capped), `xdg-open` (an `https`
    link, or Chords' own screenshot folder), `hyprctl cursorpos -j` and `hyprctl getoption
    decoration:rounding -j` (read-only, output capped at 4 KiB, 1–2 s), and `superwhisper start` / `stop`
    from the microphone button, which only shows when Superwhisper is installed.
- **Input from other programs is bounded:** clipboard pastes and drops (the window's and the text fields')
  are read by `ui/app_look.py` → `read_stream_bounded()`: at most 4 MiB (1 MiB in one-line fields) and 10 s,
  then dropped; GTK's own unbounded paste and drop handlers are replaced (`guard_text_field()`). Imported
  audio is decoded only in the engine process, up to the import length limit. The song title in the bar
  icon's tooltip has no markup or control characters.
- **Bundled data:** `engine/models/efficientat-mn10-as-mel.onnx` (19,852,578 bytes, SHA-256
  `c3e9833eade4e70d26a2dab36a22c6f5616abef38fddf75ccd25649b3034ba40`), the EfficientAT `mn10_as` audio
  tagger's weights, MIT license (`engine/models/LICENSE.efficientat`, © 2022 Florian Schmid), the same file
  Maprisma Chords ships. It is data, not a program: read only by `engine/analysis/tagger_neural.py` when the
  optional system package `python-onnxruntime-cpu` is installed (a regular file of at most 64 MiB, else not
  loaded). Without that package nothing changes for installation; the built-in classifier is used.
- **Standard installation:** no manual step. `omarchy plugin add` gives a working plugin with the packages
  listed under *Requirements*; the optional ones only improve instrument detection or enable Ask AI.
- **preview.png** and `docs/screenshots/` are real renders of the Chords 1.4.2 window (GTK's own snapshot of
  the window on a private offscreen display) with a synthetic demo song and public-domain songs; the Ask AI
  helper list shows example helpers, and the Tuner shows an injected pitch (no microphone was used). The Notes
  PDF is page 1 of a real export of the 1.3.0 demo song.

## Development

```sh
python3 -m unittest discover -s tests -t .      # 2 network tests need CHORDS_TEST_NETWORK=1
omarchy plugin validate .
python3 tools/gen_translations.py --check       # catalogs current with Maprisma Chords + tools/plugin_strings.json
./chords-core library list                      # the core CLI (same commands as Maprisma Chords' core)
```

The library part of `chords-core` (JSON on stdout; `songs` is an alias of `library`):

```sh
./chords-core library list [--search Q] [--sort added|title|last_played] [--tag T] [--source K] [--favourite]
                           [--artist A] [--style S] [--category <id|name>] [--group artist|style|category]
./chords-core library style <id> <style|none>              # a built-in key (rock, soul …) or your own text
./chords-core library categories <id> <id|name>… | none    # sets the song's categories
./chords-core library category list                        # with each one's song count ("broken": true for a broken file)
./chords-core library category add <name> [--color #rrggbb]
./chords-core library category rename <id|name> <new name>
./chords-core library category color <id|name> <#rrggbb|none>
./chords-core library category delete <id|name>            # takes it off every song
```

`list --group` adds `"group"` and `"groups": [{"key", "name", "count", "ids"}]` to the entries.

The build contract is in `docs/contract.md`, the core API in `docs/core-api.md`, and the analysis notes in
`engine/analysis/README.md`. The changes per version are in `CHANGELOG.md`.

## License

MIT, see `LICENSE`. The bundled instrument model has its own MIT license, see `engine/models/LICENSE.efficientat`.
