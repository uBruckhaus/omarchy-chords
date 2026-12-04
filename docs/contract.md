# Chords (ubruckhaus.chords): build contract

An Omarchy plugin that is a Python port of **Maprisma Chords** (`/mnt/Data/Projects/maprisma-chords`, v1.2.9,
read-only reference: never edit it). Every user-visible feature of Maprisma Chords is ported. Where the
original is the spec, port it 1:1; where Python can't do the same, the fallback is written below.

## Runtime rules (hard)

- System Python 3.14 only, **standard library + PyGObject (GTK 4.24, Gdk, GLib, Gio, Pango, GStreamer 1.28
  via `gi.repository.Gst`/`GstApp`) + pycairo**. No numpy, scipy, no pip, no venv, no setup step:
  the plugin must work right after `omarchy plugin add`. Only optional: the system package
  `python-onnxruntime-cpu`, which the engine's instrument tagger uses when present (hello `tagger`:
  "neural" | "approximate"; Settings › About shows it).
- No external programs for the work (no ffmpeg, yt-dlp). Allowed subprocesses: `hyprctl` (F12 window
  rect), `xdg-open`/`gio open`, `notify-send`, and the AI agents through the vendored `plugin_ai.py`.
  Always argv lists, never `shell=True`.
- GStreamer elements available and allowed: `decodebin`/`uridecodebin`, `audioconvert`, `audioresample`,
  `appsrc`, `appsink`, `playbin3`, `scaletempo`, `pipewiresrc`, `pulsesrc`, `level`, `spectrum`, `wavenc`,
  `filesink`, `volume`, `autoaudiosink`/`pipewiresink`.
- Security baseline of the house (see the `omarchy-plugins` skill section 3): private dirs 0700, files 0600,
  atomic writes (temp `O_CREAT|O_EXCL|O_NOFOLLOW` + rename), non-truncating locks, validated
  `$XDG_RUNTIME_DIR`, bounded reads of anything from the network or disk, untrusted text shown as plain text.

## Layout (who owns what)

| Path | Owner | Port of |
|---|---|---|
| `manifest.json`, `README.md`, `docs/contract.md`, git commits | lead (Claude main) | – |
| `chords/` (pure stdlib core, no GTK, no Gst) | subagent **core** | `packages/maprisma_chords_core/lib/src/*.dart` (+ `ai/`) |
| `chords/ai/` | subagent **core** | `lib/src/ai/*.dart`, on top of vendored `plugin_ai.py` |
| `chords/i18n.py` + `translations/*.json` | subagent **core** | `translations_generated.dart` + `translations/` |
| `engine/` except `engine/analysis/` | subagent **engine** | `engine/src/{main,engine,protocol,decode,player,mixer,wsola,capture,youtube,fsutil}.rs` |
| `engine/analysis/` + `tests/analysis/` | **agy** (Antigravity) | `engine/src/analysis/*.rs` |
| `chords_app.py`, `ui/app.py`, `ui/model.py`, `ui/library_page.py`, `ui/settings_page.py`, `ui/ask_ai_page.py`, `ui/help_page.py`, `ui/suggested_videos.py`, `ui/theme.py`, `chords-toggle`, `BarWidget.qml`, F12 | subagent **ui-shell** | `flutter_app/lib/{main,app,home,model,library_page,settings_page,settings_store,ask_ai_page,help_page,suggested_videos_card,theme,skin,appearance,app_look,services,core_bridge,window,labels,open_uri}.dart` |
| `ui/sheet_page.py`, `ui/practice_page.py`, `ui/chord_diagram.py`, `ui/piano_diagram.py`, `ui/bass_diagram.py`, `ui/band_lanes.py`, `ui/notation_lane.py`, `ui/timeline_view.py`, `ui/pdf_export.py` | subagent **ui-sheet** | the Dart files of the same names |

Never edit a file you don't own. If you need something from another owner, write it into
`docs/requests/<you>-to-<owner>.md` and code against the name the 1:1 rule below predicts. Do not commit;
the lead commits.

## The 1:1 naming rule (how parallel work fits together)

- Dart `lib/src/foo.dart` → `chords/foo.py`; Flutter `lib/foo.dart` → `ui/foo.py`; Rust `src/foo.rs` → `engine/foo.py`.
- Classes keep their names; methods, functions, fields and named parameters become `snake_case`
  (`Song.fromJson` → `Song.from_json`, `toJson` → `to_json`, `transposeBy` → `transpose_by`).
  Dart getters become properties. Enums become `enum.Enum` with the same member names in snake_case.
- **JSON on disk and on the wire keeps the original keys exactly** (camelCase stays camelCase), so a song
  folder of Maprisma Chords and of Chords have the same files.
- Data classes: `@dataclass` with `from_json(cls, dict)` / `to_json(self) -> dict`.

## Engine process (the contract is `maprisma-chords/engine/README.md`)

`engine/` is a separate process: `/usr/bin/python3 -I <plugin>/engine/main.py` (CPU-heavy pure-Python
analysis must not freeze the GTK main loop). It speaks **exactly the JSON-lines protocol of
`maprisma-chords/engine/README.md`**: same commands, params, replies, events, error codes, analysis result
shape, file-safety rules, process rules (exit on stdin EOF/`quit`, `PR_SET_PDEATHSIG` via `ctypes`,
64 KiB request lines). `hello.version` = the plugin version.

- `engine/decode.py`: GStreamer `uridecodebin ! audioconvert ! audioresample ! appsink`
  (F32LE). Gives `Decoded(mono_22050: array('f'), stereo: array('f') | None, stereo_rate: int,
  duration: float, sample_rate: int, channels: int, title: str | None, genre: str | None)`. `genre` is the
  file's first `GST_TAG_GENRE` (control characters dropped, trimmed, at most 80 characters); the `load`
  reply carries it as the optional field `genre` for local files only and only when the file has one
  (additive, as in Maprisma Chords' engine README; the window maps it to a Library style).
- `engine/player.py`: `playbin3` (or a pipeline) with `scaletempo` so speed 0.4…1.2 keeps the pitch
  (seek with `rate`, also above 1; `speed` takes `factor` 0.4…1.2, anything else is `bad_request`, the
  same range as Maprisma Chords' engine; Practice offers 0.5…1.0 unless Settings › Practice and export ›
  Practice speed range is "wide"), A–B loop, `position` events every ~30 ms, `ended`, `playback_error`.
- `engine/capture.py`: Listen = record the default sink's monitor (`pipewiresrc` with
  `stream.capture.sink=true` / target the default sink, fallback `pulsesrc device=<default>.monitor`),
  48 kHz stereo WAV, `level` for RMS, silence-before-the-song skipped, stop on silence / max_seconds.
- `engine/youtube.py`: port of `youtube.rs` (Innertube player request with the same client list, m4a
  stream, chunked download with a 250 MB cap, search for suggested videos) with `urllib`/`http.client`
  + `ssl.create_default_context()`; audio saved as `dest_dir/audio.m4a`, reused offline.
- `engine/analysis/__init__.py` (agy) exports:

  ```python
  def analyse(x: array, rate: int, *, stereo: tuple[array, int, int] | None, cancel: threading.Event,
              progress: Callable[[str, float], None], capture_level: str = "max") -> dict
  def analyse_melody(x, rate, *, beats=None, key=None, cancel, progress) -> dict   # {"notes", "sections"}
  def analyse_band(x, rate, *, beats, cancel, progress) -> dict                     # {"is_band", "instruments", "bass", "drums"}
  ```
  `x` = mono float32 at 22050 Hz (`array('f')`), `stereo` = (interleaved float32, channels, rate) or None.
  Result dicts exactly as *Analysis result* in the engine README (3-decimal times). `cancel.is_set()` →
  raise `engine.analysis.Cancelled`. `progress(stage, fraction)` with stage `analyse`/`melody`/`band`.
  The instrument tagger (EfficientAT ONNX in Rust) has no ONNX runtime here: replace it by a hand-made
  timbre classifier on the same labels (Guitar, Guitar 1/2, Violin, Saxophone, Trumpet, Flute, Keys, Bass).
  Budget: a 4-minute song analyses in under ~90 s on this PC (Ryzen desktop). FFT: a fast iterative
  radix-2 real FFT in pure Python with precomputed twiddles, or GStreamer `spectrum` via `appsrc` – pick
  what meets the budget and say why in `engine/analysis/README.md`.

The UI talks to the engine through `ui/core_bridge.py` (ui-shell): spawns the engine, writes requests with
ids, reads replies/events on a thread, delivers them on the GLib main loop (`GLib.idle_add`).

## Core (`chords/`) used directly by the UI

The UI imports `chords.*` in-process (port of `maprisma_chords_core`: theory, shapes, simplifier, song,
formats, tab, melody, band, library, paths, i18n, cli). Paths of this plugin (not Maprisma's):

| What | Where |
|---|---|
| Settings | `~/.config/omarchy/chords/settings.json` |
| Library | `~/.local/share/omarchy-chords/library/` (same per-song file format as Maprisma Chords) |
| Exports | `~/Documents/Chords/` |
| F12 shots | `~/Pictures/Chords/` |

`chords/cli.py` + `chords-core` launcher: the same commands as `cli.dart` (parse, simplify, shape,
library list/show/add/rename/tag/favourite/style/categories/category/delete/undo/trash/remove-audio/size).

**Library groups** (`docs/library-groups.md`, shared with Maprisma Chords; the format must stay identical):
`entry.json` optional `"style"` (built-in key or own text, 1–40 chars) and `"categories"` (≤ 20 ids, written
only when non-empty; a broken value reads as none, unknown ids are dropped on the entry's next write while
`categories.json` reads fine), `<library>/categories.json` `{"version": 1, "categories": [{"id": "c-<12 hex>",
"name", "color": "#rrggbb"|null}]}` (≤ 200, file order = display order, written atomically 0600 under the
library lock, read bounded without symlinks; a broken file reads as none and is not overwritten until the user
changes the categories). Settings `library_group` (`none|artist|style|category`), `library_filter_artist` /
`_style` / `_category` (`""` = All, else the lower-case artist, the lower-case style, a category id),
`library_collapsed_groups` (`"<kind>:<key>"`, ≤ 500, keys over 300 characters only for the session).
Code: `chords/styles.py` (port of styles.dart), `chords/library.py` (categories, groups, facets),
`ui/library_groups.py` (port of library_groups.dart: drop-downs, group cards, dialogs).

`chords/i18n.py`: `tr(text, **args)` keyed by the **English text** like the original catalogs; 8 languages
(en de fr es it pt nl pl); language = setting, else system (LC_ALL/LC_MESSAGES/LANG), else en. Catalogs in
`translations/<lang>.json` (generated from `translations_generated.dart` by `tools/gen_translations.py`).

## AI

Ask AI (song by title/artist, check the detected chords, beginner tips and strumming, suggested videos)
uses the vendored `plugin_ai.py` (API 3: the agents signed in on the PC — Claude Code, Codex, pi … — and
model servers on loopback ports; no promise where a question goes, every send names its destination with the
forwarding warning; look-ups only, no tools except web where the original allows it). **Automatic** (Uwe's rule):
setting `ai_enabled` None = on while a helper is ready (`chords.ai.ask_ai.helper_states()`), the user's
switch (True/False) always wins; Settings › AI lists the helpers with their notes (through `tr()`) and picks
one; the Ask AI page shows a closable token hint (`ai_token_hint`). **Nothing is sent to an AI without an
explicit user action** (a button press; Enter in the Library's quick-add field only searches). Prompts are ported from `ai/prompts.dart`; answers go through `ai/sanitize.dart`'s rules and the
original validation; **never lyrics**; nothing changes until the user presses Apply.

## UI

- One normal GTK 4 window (not layer shell), class/app id `org.omarchy.chords`, tiled by Hyprland,
  close hides it, `chords-toggle` (singleton, PID file, SIGUSR1 = toggle; argv `--page …` and a file/URL
  like the original, also `file://` URIs) shows/raises/hides it. SIGUSR1 is ignored from the first line of
  `chords_app.py` until GLib's signal source is installed; the PID file is written atomically; a `flock`
  serialises toggles. Bar icon `BarWidget.qml` toggles it (left click), right click opens Practice of the
  last song, middle click Settings; green while playing/listening, accent while busy, plain once the
  status file's pid/starttime is gone from /proc.
- App-launcher entry (`ui/launcher_entry.py`, setting `launcher_entry`): **opt-in, asked once**. `None`
  (default) = not asked yet, nothing written, the Library shows a card "Show Chords in the app launcher?"
  with **Add** (`True`: written and kept in sync at every start) and **Not now** (`False`: nothing written);
  Settings › Window › Show in the app launcher is on only for `True`, off removes the files. A managed entry
  already there with `None` (an earlier build wrote it unasked) counts as `True`, untouched. It is a managed
  `~/.local/share/applications/org.omarchy.chords.desktop` (`Exec=<chords-toggle> %U`, `TryExec` = the
  same path, `StartupWMClass=org.omarchy.chords`, audio MIME types) and its icon in
  `~/.local/share/icons/hicolor/scalable/apps/org.omarchy.chords.svg`, written off the main loop, atomic,
  0644, marked "Managed by ubruckhaus.chords"; never replaces or deletes an unmanaged file; off removes both.
- Pages as in the original: sidebar (Library, Sheet, Practice, Settings, Help; collapse; light/dark
  button), Esc/Ctrl+L/Ctrl+,/Ctrl+V/F12/Space/←/→/P/N keys, drag & drop of files and links, paste.
- Colours follow the Omarchy theme live (`palette.py`, `~/.local/state/omarchy/current/theme`); Appearance
  desktop/light/dark; Corners (`corners.py`); App skin choices of the original.
- Drawing (diagrams, lanes, timeline, notation) with `Gtk.DrawingArea` + cairo; PDF with
  `cairo.PDFSurface` (A4/Letter), ChordPro `.cho` next to it.

## Tests

`python3 -m unittest discover -s tests` (stdlib unittest). Port the original's tests for your area
(`packages/maprisma_chords_core/test`, `flutter_app/test`, the `#[cfg(test)]` modules in the Rust files) as
far as they apply. Engine/analysis tests use synthetic signals (port `analysis/synth.rs`); no network, no
audio device in the default run (mark real-device/network tests `@unittest.skipUnless(os.environ.get(...))`).
GUI tests run offscreen with `GDK_BACKEND=broadway` (`gtk4-broadwayd :9`) or just build widgets without
showing them. Never open a window on the user's desktop, never touch the real `~/.config`/`~/.local`
data in tests (point `HOME`/`XDG_*` at a temp dir), never move the mouse.
