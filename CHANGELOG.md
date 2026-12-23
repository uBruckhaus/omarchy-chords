# Changelog

## 1.5.0 (2026-12-23)

- **Synchronized Guitar Griffe Timeline Lane** (`ui/griffe_lane.py`, `ui/timeline_view.py`, `ui/chord_diagram.py`, `chords/shapes.py`, `chords/settings.py`, `ui/model.py`): adds a beat-locked Guitar Griffe fingering lane directly alongside Notation with sticky active grip card, sustain rail, anti-collision sizing, next-chord anticipation countdown bar, Open/Barre voicing switcher, Capo badge & nut tint, graduated string gauges, and quick Left-handed mirror toggle (persisted via `timeline_griffe`).
- **1-click Starter Song onboarding** (`ui/library_page.py`): empty Library now offers a **Load starter song** button (`Campfire Acoustic`, G–D–Em–C, 96 BPM) alongside **Choose a file**, translated in all 8 languages.

## 1.4.18 (2026-12-05)

- **Closing never clears the bar icon while the engine may still run** (#16363 review on `6f6929c`): when
  shutdown could not confirm the engine process was reaped, `do_shutdown` used to write an idle status
  (`force_stop`) and the bar icon went plain while that process could still hold the microphone. Now
  `EngineClient.dispose_sync()` returns None only when no engine process remains (none started, or reaped
  after quit/TERM/KILL), else the engine's pid and start time (`/proc/<pid>/stat` field 22, read while it is
  still our unreaped child, so the pid cannot have been reused). `ChordsModel.dispose()` keeps it
  (`engine_left_running`), and `ChordsApp.do_shutdown()` → `write_status(force_stop=True, engine_left=…)`
  writes it as `"left_engine": {"microphone": true, "pid", "starttime"}` (`pidfile.left_engine_entry`). The
  status file is never deleted, and the final write is the last one (`_status_final`).
- **A new window does not clear it either**: its first `write_status()` reads the status the last window
  left (`pidfile.carried_left_engine`: one bounded read, no links followed) before replacing it, and every
  status it writes carries that `left_engine` while `/proc/<pid>/stat` still has that start time
  (`pidfile.alive_left_engine`); once the process is gone or its pid belongs to another process, it is
  dropped. When this window's own engine is left at its end, that entry replaces the carried one.
- **No gap while the window ends** (agy r1): `do_shutdown()` first writes the engine that runs now as
  `left_engine` (`ChordsModel.engine_process()` → `EngineClient.process_identity()`), before anything blocks
  or resets the signals; the final status drops it only once `dispose_sync` reaped the engine. Removing
  GLib's signal sources puts SIGUSR1/TERM/INT/HUP back to their default (end the process), so they are
  set to `SIG_IGN` right after for the rest of the shutdown: a bar click or a second TERM cannot end it
  halfway, and a kill at any point leaves the bar green while the engine lives.
  `pidfile.process_starttime()` reads at most 4096 bytes as ASCII (`errors="replace"`: a process name
  may hold any bytes) and never raises; `carried_left_engine()` takes only a status file of this user
  (`st_uid`) and ignores JSON that raises `RecursionError`.
- **BarWidget.qml** checks `left_engine` with a second `/proc/<pid>/stat` read (`leftProcFile`,
  `readLeftProc`) on the same 15 s timer and status-file watch, no new process: the icon is green with "the
  microphone is on" while that process lives with that start time, also after the window ended, and the
  window's own status works as before. No new strings (the tuner page shows nothing new: its "Close Chords
  to end it" message would not be true for an engine a previous window left). Tests:
  `tests/ui_shell/test_v1418_engine_left.py` (a fake process that ignores TERM/KILL, a reaped one, the model,
  the carried entry alive/gone/reused/malformed, `ui/app.py` as source, and BarWidget.qml's own
  `readStatus`/`readProc`/`readLeftProc`, `active` and tooltip run in qjs).

## 1.4.17 (2026-12-05)

- **The tuner never says "off" while the microphone may be open** (#16363 review on `9937d34`): when the
  engine neither confirms `tuner_stop` nor is confirmed gone after the kill, the window used to dispose the
  client, synthesize `EngineExitedEvent(-9)` and clear the microphone indicator. Now
  `ChordsModel._end_engine_for_tuner()` accepts only `kill_process() is True` (the process was reaped);
  `EngineClient.kill_process()` returns True only for a reaped process (False if it did not end within 2 s,
  and after `dispose_sync`). Anything else (False, an error, an engine without `kill_process`) keeps the
  engine, synthesizes nothing, and keeps `tuner_listening` on with the new error "Could not stop the
  microphone: the engine did not exit. Close Chords to end it." (`_tuner_mic_stuck`). Meanwhile
  `start_tuner()` and tuner-setting restarts send nothing; a failed start whose stop is unconfirmed shows
  the tuner on too. It clears only on a confirmed `tuner_stop` (pressing Stop again), the engine's own
  `TunerStoppedEvent`, or the real `EngineExitedEvent` from `EngineClient._on_exit` after the reader thread
  reaped the process. The new string is in all 8 languages (`tools/plugin_strings.json` →
  `tools/gen_translations.py`). Tests: `tests/ui_shell/test_v1417_stop_unconfirmed.py` (fake engines whose
  stop times out and whose kill returns False/None, raises, or is missing).
  `translations/*.json` are regenerated from Maprisma Chords 1.7.15's catalogs (`05cab0c`), which carry the
  same text with "Maprisma Chords" (kept as the generator keeps every original key).
- **Never silent, and closing ends it** (agy r1): the error is also a notice (a toast on every page, a
  desktop notification while the window is hidden). `write_status()` reports `"microphone": true` while the
  tuner listens or its stop is unconfirmed (`ChordsModel.microphone_active`), and the bar icon is green with
  "Chords: the microphone is on" (8 languages in `I18n.js`). While unconfirmed (`tuner_mic_stuck`),
  `ChordsApp.hide_window()`, which every close goes through (close button, Ctrl+W, Esc, the bar icon),
  calls `quit_app()` instead: `do_shutdown` → `model.dispose()` → `EngineClient.dispose_sync` (quit, TERM,
  KILL), so "Close Chords to end it" is true. `start_tuner()` checks again after waiting for a stop in
  flight and for the practice pause; a reference tone is not sent while stuck and never clears the error.
- **Copilot's helper note is translated**: the vendored `plugin_ai.py` (`9dfab9c`) describes GitHub Copilot as
  "Shell, file reads and writes, web, memory and its GitHub MCP server denied." (its argv also has
  `--deny-tool=read --disable-builtin-mcps`); Settings › AI and the Ask AI page showed that sentence in
  English. `ui/labels.py` `HELPER_NOTES` has the new sentence instead of the old one, and
  `translations/*.json` carry it in all 8 languages, generated by `tools/gen_translations.py` from Maprisma
  Chords 1.7.15's catalogs (the old sentence is gone from `tools/plugin_strings.json`). Test:
  `tests/core/test_v1417_copilot_note.py` (every fixed plugin_ai note is known and translated in every
  language).

## 1.4.16 (2026-12-05)

- **Owner check on the connection itself** (#16363 review): `plugin_ai.py` re-vendored from the shared
  library (`9dfab9c`, API 5). Before the first byte of a model server request, `check_peer()` reads the
  owner of the socket that accepted this very connection (its server side in `/proc/net/tcp(6)`, matched
  by our address and port, ESTABLISHED or SYN_RECV); it must be your account or a system service, so a
  listener that replaced the one seen at discovery is checked itself, and nothing is sent otherwise. Copilot
  also runs with `--deny-tool=read --disable-builtin-mcps`. Tests: `tests/core/test_plugin_ai_sync.py`
  pins `9dfab9c` and checks that another account's listener receives no byte.
- **A tuner stop waits for the engine** (#16363 review): `ChordsModel.stop_tuner()` keeps the tuner on and
  busy (`tuner_stopping`) until the engine confirms `tuner_stop` (it answers once the microphone is
  closed). A stop that fails or gets no answer within 5 s (`EngineClient.TUNER_STOP_TIMEOUT`) ends the
  engine process (`EngineClient.kill_process`, SIGKILL; the microphone closes with it) before the state
  clears, with the notice "The audio engine stopped." The stop after a failed start is confirmed the same
  way (the start stays busy until then). Every stop joins the one `tuner_stop` in flight
  (`_begin_tuner_stop`), also the stop after a failed start, and the engine answers a `tuner_stop` sent
  while another is pending only once the microphone is closed. A tuner setting changed while a stop is
  pending (instrument, preset, A4, locked string, chromatic) is only stored and never restarts the
  microphone; a restart scheduled before a stop is dropped by it.
- **Bounded DNS lookups for rhythm downloads** (#16363 review): at most 2 lookups at once for the whole
  window, across all dialogs and downloads (`MAX_RHYTHM_DNS_LOOKUPS`); a timed-out lookup keeps its place
  until its thread has ended; with no free place the download fails at once without a lookup.
- **Coalesced engine lines and rhythm updates** (#16363 review): the engine reader hands lines to the
  window through one drain callback at a time, in order; a rhythm tick that follows a tick still waiting
  replaces it (latest wins). Live rhythm edits (tempo, swing, volume, mutes …) keep one `rhythm_update`
  in flight and one pending set of parts, sent from the latest values.

## 1.4.15 (2026-12-05)

- **One endpoint per model server** (#16741 review of the shared library, same code here): `plugin_ai.py`
  re-vendored from the shared library's `api3-maint` branch (`e262814`). A model server is reached only at
  `127.0.0.1:<port>`, the address the send notice names; the former fallback to a separate `[::1]` listener
  on the same port is gone. The port ownership check still reads `/proc/net/tcp6` (a dual-stack socket can
  take IPv4 connections). Tests: `tests/core/test_plugin_ai_sync.py` pins `e262814`.

## 1.4.14 (2026-12-05)

- **The coach's send notice lists the song details that go along** (#16363 review): a coach question on
  the Ask AI page carries the open song's title, artist, instruments, key, capo, tempo and chords when
  present; the pinned notice now lists exactly those fields ("Sent along from the open song: …"), and the
  send carries only the fields that notice showed, taken at the click (`ChordsModel.coach_context_fields`,
  `ask_guitar_coach(shown_context=)`). A notice rendered before a song was opened sends nothing from it.
- The send is also bound to the song the notice was drawn for: when an import or another window opened
  a different song between the frame and the click, nothing from either song goes along. Detected
  instrument names are cleaned like every other song text (one line, at most 32 characters, at most 8;
  `clean_instruments`), in the prompt and in the notice alike.
- The Sheet's Ask AI menu and the Ask AI page's current-song card say what their two buttons send (chords, key and tempo; tips also the capo; the
  check also when each chord is played; never title or artist).
- 8 languages; README section on the send notice updated.

## 1.4.13 (2026-12-04)

- **Hybrid YIN + spectral harmonic tuner** (`engine/tuner.py`, `engine/engine.py`): upgraded live
  pitch detection with zero-phase bandpass pre-filtering and Hann-windowed spectral harmonic
  arbitration, eliminating octave/harmonic confusions (e.g. guitar E2 ↔ E4, G3 ↔ G4) and 50/60 Hz
  mains hum interference. `tuner_start` now accepts validated `min_hz` and `max_hz` range bounds
  (`28..1400 Hz`).
- **Tuner stabilization & range-bounded detection** (`chords/tuner.py`, `chords/engine.py`,
  `ui/core_bridge.py`, `ui/model.py`, `ui/tuner_page.py`): added `TunerStabilizer` (string-switch
  hysteresis, harmonic-jump guard, brief unvoiced dropout hold for decaying high strings, and
  median/EMA pitch smoothing with immediate fast-turn tracking) and wired the active preset's
  frequency bounds (`tuner_detection_range`) into live tuning.

## 1.4.12 (2026-12-04)

- **Ask AI with agy works again**: agy's `-p` needs the prompt as its argument, so the stdin-only form of 1.4.11
  (`agy … -p`, prompt on stdin) failed with "flag needs an argument". agy now gets the question as one
  stream-json user message on stdin (`--input-format stream-json --output-format stream-json`, no `-p`) and the
  answer is read from its final `result` event; the prompt still never appears in process arguments.
  Re-vendored `plugin_ai.py` from omarchy-plugin-ai 1494f0a (also: a question with a lone surrogate, e.g. from a
  non-UTF-8 file name, is cleaned instead of failing; agy's answer lines are split on LF only).
- README: the Ask AI section no longer says some helpers take the question as a command-line argument.

## 1.4.11 (2026-12-04)

Marketplace review (#16363, 2026-12-04), two Mediums at `593f967`:

- **Every AI click is bound synchronously to the exact helper ID rendered in that page's notice**
  (`ui/ask_ai_page.py`, `ui/library_page.py`, `ui/model.py`): `AskAiPage` and `LibraryPage` now track
  `self._ai_shown_helper`, set only when that page's visible notice actually rendered the helper's
  destination and forwarding warning (`None` whenever empty, hidden, probing, or unavailable). Every send
  handler (`AskAiPage._send()` for Ask/Enter, `AskAiPage._fill_context()` for tips/chord-check, and
  `LibraryPage._go_clicked()` / `_ask_ai()`) captures `self._ai_shown_helper` synchronously on click and
  passes `shown_helper=` into `ChordsModel`. All four AI send methods in `ChordsModel` (`ask_ai_for_song`,
  `ask_guitar_coach`, `ask_tips`, `ask_check`) now bind `shown_helper` synchronously before `spawn(...)`
  and never re-read `self.ai_helper_shown` after dispatch or `await`, so a discovery result arriving
  between render, click, and dispatch fails closed (`HelperChanged`) and sends nothing without fresh
  confirmation.
- **Ask AI send notice pinned outside the scroll view** (`ui/ask_ai_page.py`): moved `self.send_notice`
  (`ask-ai-send-notice`, together with the helper selector bar) out of `Gtk.ScrolledWindow` into a fixed
  non-scrolling header bar (`self.pinned_bar`) above the scrolled body, so the destination and forwarding
  warning can never scroll off-screen while Ask, Enter, or the song-context tips/chord-check controls are
  visible and clickable.
- **`plugin_ai.py` re-vendored from the shared library (`4bba707`)**: every CLI helper now receives prompts
  on stdin (never in process argv), and `ask_argv()` rejects `{prompt}` placeholders; `plugin_costs.py`
  remains unshipped.

## 1.4.10 (2026-12-04)

Marketplace review (#16363, 2026-12-04), two Mediums: (a) the Sheet's Ask AI menu sent the song's data
without naming the helper or warning that it may forward it, and the Ask AI page's Ollama warning went away
with the closable token hint; (b) a same-user OpenAI-compatible listener on a loopback port was taken as
proof that a model runs on this computer, so a local forwarding service could get the full prompt while the
window said the data stays here. Chords now promises nothing about where a question goes, for any helper.

- **Every send names its destination first, with an always-visible forwarding warning** (`ui/labels.py` →
  `send_notice()`, `helper_destination()`, `helper_forwarding()`): the agent's name, or the server, model and
  address taken from the helper id ("llama-server · gemma at 127.0.0.1:8080"), and "*Helper* may pass your
  question on to other services (for example a cloud model); Chords cannot check this." Shown on the Ask AI
  page above all its send buttons (`ui/ask_ai_page.py` → `_fill_send_notice()`; not part of the token hint,
  so closing or switching that off keeps it), at the top of the Sheet's Ask AI menu above "Beginner tips and
  strumming" and "Check the detected chords" (`ui/sheet_page.py` → `_ai_menu()`, filled again each time it
  opens) and under the Library's quick-add field. A question still only goes to the helper the window named.
- **No locality promise anywhere**: "Runs on this PC", "never leaves this computer", "(Local)", "nothing
  leaves this PC" and "local LLM" are gone from the window, the helper notes, the README and all eight
  translation catalogs (`tools/gen_translations.py` leaves Maprisma Chords' texts with such promises out).
  `ui/labels.py` → `helper_runs_here()` is gone; `chords/ai/ask_ai.py` → `is_local_helper_id()` is now
  `is_first_tier_id()`, used only for Automatic's order (agents, then llama-server / LM Studio, then Ollama:
  unchanged) and the token hint's cost wording. `OLLAMA_NOTE` is gone; helper states carry no "local" key.
  `HelperNotLocal` / `ollama_model_is_local()` are now `OllamaCloudModel` / `ollama_model_not_cloud()` (the
  same best-effort cloud-model filter, no promise).
- The token hint is about cost only (an agent's tokens or plan; llama-server and LM Studio use no API tokens
  of an online service; Ollama's cloud models count against the ollama.com account).
- `plugin_ai.py` re-vendored from the shared library (omarchy-plugin-ai d4d39b8, API 3: `destination()`,
  `FORWARDING_WARNING`, no "nothing leaves this PC" note, `is_local()` only an ordering tier, `ask(approved=)`
  instead of `require_local=`); `plugin_costs.py` still not shipped.
- Unchanged: Chords' Automatic order, one request per question without a resend, no fallback to another
  helper, no `ollama.service` start.
- Release review round 1: Enter in the Library's quick-add field only searches; its notice no longer carries
  a direct-send "Ask AI" action (sending happens only from the **Ask AI** button right above the destination
  and forwarding warning). `SheetPage.refresh()` now refreshes the Sheet's Ask AI popover notice, pinned
  helper id and direct-send button sensitivity before its signature early-return, and passes the helper id
  actually rendered in the popover as `shown_helper` so a background helper probe finishing while the menu is
  open can never send without first rendering that helper's destination and forwarding warning.

## 1.4.9 (2026-12-04)

`plugin_ai.py` re-vendored from the shared library (omarchy-plugin-ai 1ec3e68) with its `vendor.py`, unchanged
(the library absorbed Chords 1.4.8's local changes: one request per question, no `ollama.service` start).
The library's `plugin_costs.py` is not shipped: Chords never imports it. Chords keeps its own Automatic order (agents
first), `is_local_helper_id()`, `OLLAMA_NOTE` and `helper_runs_here()`.

- **Structured output for schema questions** (`plugin_ai.py` → `_server_body()`, `_ask_server()`): a local
  server gets the answer's JSON schema in its one request at temperature 0 (Ollama `format`, llama-server /
  LM Studio `response_format: json_schema`). A server that refuses the schema (HTTP 400) is an error, never a
  second request without it.
- **An Ollama question reads `GET /api/tags` once before its one `/api/chat`** and stops without sending when
  the model is not listed or is listed as a cloud one; Ollama's cloud models are left out of the helper list
  (`_server_models()`). Best effort only: Ollama still never counts as local.
- **No more `pi:<provider>/<model>` entries** (agents are never local; `pi_models()` / `_local_url()` are gone
  from the library): a stored `pi:…` choice in Settings › AI is not ready, so Ask AI stops with "… is not
  available" (`HelperUnavailable`) and never switches to another helper. Agents never start a model server.
- `chords/ai/ask_ai.py`: the pi/Hermes note rewrite in `helper_states()` and the `pi:` branch in `helper_for()`
  are gone (dead with the new library). The three plugin_ai note sentences that no longer exist ("Its model
  runs on this PC.", "Local model ({0}) through pi.", "Starts {0} when asked.") left `ui/labels.py` and the
  translation catalogs.
- `tests/core/test_plugin_ai_sync.py` checks that both vendored files equal the library's 1ec3e68;
  `tests/core/test_v149_plugin_ai.py` covers structured output, a refused schema, a listed cloud model and a
  stored `pi:…` choice. README updated (no local pi models; only `llama-server.service` is ever started).

## 1.4.8 (2026-12-04)

Marketplace review (#16363, 2026-12-04), Medium: the Ask AI page promised that a question to Ollama stays
local, but the chat request names the model only and was resent while Ollama answered 503, so a change after
the `/api/show` check could still send the question through Ollama's cloud forwarding.

- **One request per question, never a resend** (`plugin_ai.py` → `_ask_server()`): the 503 "still loading"
  loop is gone for every local server; any failure, also a 503, is an error ("… is still loading the model:
  ask again in a moment"), never a second request.
- **Ollama no longer counts as local** (`chords/ai/ask_ai.py` → `is_local_helper_id()`, `helper_states()`):
  Ollama can not bind a chat request to the model that was checked, so no per-send guarantee exists. Only
  `llama:` and `lmstudio:` are "on this PC". Every `ollama:` entry is kind "ollama" with tokens "plan" and
  local False (no "(Local)" label) and the note "Ollama can forward a question to a cloud model: Chords does
  not count it as local." instead of plugin_ai's "nothing leaves this PC".
- **One Automatic order everywhere** (`chords/ai/ask_ai.py` → `automatic_order()`, `automatic_helper()`):
  signed-in agents, then llama.cpp / LM Studio, then Ollama, so Automatic only reaches Ollama when no
  agent and no local server is ready. `helper_states()` lists in this order, and `choose_helper()`,
  `ChordsAi._resolve_helper()` (`chords/ai/prompts.py`), `ui/model.py` → `ai_helper_in_use` /
  `ai_ready_helpers`, the Ask AI page's drop-down and Settings › AI all use it: the helper the window shows
  is the one a question goes to (no `HelperChanged` loop), and Settings' "The first one that is ready"
  means the first one in its list.
- **A direct Ollama question never starts `ollama.service`** (`plugin_ai.py` → `_prepare_local(start=False)`
  from `_ask_server()`): Ollama that is down stops the question with "Ollama is not running".
- The window decides "runs on this PC" by the helper id (`ui/labels.py` → `helper_runs_here()`, used by the
  Ask AI page's hint and helper drop-down and the Library's Ask AI hint), so no state can label Ollama local.
  For Ollama the hints now say "Every question goes to Ollama · …" / "Ollama can forward a question to a
  cloud model, so Chords does not promise that it stays on this PC …" and "Ask AI sends the title to …, which
  may forward it to a cloud model."; the agent hint names only llama.cpp and LM Studio as free local LLMs.
- The 1.4.7 cloud-model filter (`ollama_model_is_local()`, `/api/tags` listing) stays as a best-effort extra,
  no longer as a promise.
- New and changed strings in all 8 languages (`tools/plugin_strings.json`, `tools/gen_translations.py`).

## 1.4.7 (2026-12-04)

Marketplace review (#16363, 2026-12-04), Medium: Ollama cloud models were shown as on-device.

- **An Ollama cloud model is never used and never shown as "on this PC"** (`chords/ai/ask_ai.py`):
  Ollama's local daemon can forward a prompt to a cloud model (`gpt-oss:120b-cloud`, `glm-4.6:cloud`, or a
  model made from one; `remote_model` / `remote_host` in `/api/tags` and `/api/show`).
  - `helper_states()` lists such a model as kind "cloud", not ready and not local, with the note "Ollama
    runs this model in the cloud: Chords does not use it." (all 8 languages), so it is never offered,
    never picked by Automatic, and a saved choice of it stops with "… is not available".
    `remote_*` fields inside an entry's `details` count too; when Chords' own `/api/tags` read fails or has
    no model list, every Ollama model is listed as "unchecked", not ready and not local, with "Ollama's
    model list could not be checked: Chords does not use its models now." (fails closed).
  - `AskRunner.run()` checks every `ollama:<model>` right before sending: `ollama_model_is_local()` asks
    `POST /api/show` for exactly that model and accepts only HTTP 200 with `details` and no `remote_*`
    field, for a name without a `cloud` part. Anything else (an error, a timeout, a stopped server, an odd
    answer) raises `HelperNotLocal` and nothing is sent. There is no confirmation path for cloud models.
- README *Service management* says exactly which questions can start `llama-server.service` /
  `ollama.service` (a direct `ollama:` question never does; pi or Hermes on a loopback model can).
- Translations regenerated with `tools/gen_translations.py` (also picks up Maprisma Chords 1.7.6's
  "Search YouTube" wording; the unused "Find videos & streams" entry is gone).

## 1.4.6 (2026-12-04)

Leftover Lows of the 1.4.5 agy reviews, and Maprisma Chords 1.7.5's helper rule:

- **An agent never counts as local** (`chords/ai/ask_ai.py` → `is_local_helper_id()`, `helper_states()`):
  only llama.cpp, Ollama and LM Studio (`llama:` / `ollama:` / `lmstudio:`) are shown as "runs on this PC";
  pi or Hermes with a local default model and `pi:<provider>/<model>` are agents (their settings can
  switch to an online model under the same id), so the helper id a question is tied to also fixes what
  the window promised.
- A click before the first helper check finished sends nothing (`ui/model.py` → `ask_ai_for_song()`,
  `ask_guitar_coach()`, `ask_tips()`, `ask_check()` take the shown helper before waiting for the check):
  the window names the helper first and the user asks again.
- A chosen helper that stopped (`HelperUnavailable`) makes the window check the helpers again
  (`ui/model.py` → `ai_error_text()`), so the hints no longer show it as ready.
- `ChordsAi.resolve_helper()` probes the helpers once, also when it names a changed helper.
- Clipboard paste and drops get a 10 s deadline before the other program hands over its data
  (`ui/app_look.py` → `offer_deadline()`, used by `ui/home.py` → `paste_from_clipboard()`, `_drop()`).
- The YouTube search cache keeps at most 64 searches (`ui/model.py` → `search_videos_for_song()`).

## 1.4.5 (2026-12-03)

Marketplace review (#16363, 2026-12-03), both Mediums:

- **A chosen AI helper that is not available is never replaced by another one**
  (`chords/ai/prompts.py` → `ChordsAi.resolve_helper()`): when the helper chosen in Settings › AI (for
  example a local LLM that is not running) cannot answer, Ask AI stops with "<helper> is not available.
  Start it or choose another helper in Settings › AI." (`chords/ai/ask_ai.py` → `HelperUnavailable`,
  `ui/labels.py` → `error_text()`) instead of sending the question to the first signed-in agent. Only
  Automatic picks a helper by itself. The window says so where Ask AI is pressed (`ui/model.py` →
  `ai_helper_in_use` / `ai_helper_unavailable`, `ui/library_page.py`, `ui/ask_ai_page.py`), and
  `ask_ai.choose_helper()` has no fallback either.
- **YouTube is searched only on an explicit click** (`ui/model.py` → `ask_ai_for_song()`, `open()`): Ask
  AI no longer searches YouTube for a song it writes out, and opening such a song no longer searches
  either, so "the question never leaves this computer" holds for a local helper. The videos card
  (`ui/suggested_videos.py`) shows a **Search YouTube** button; it, Retry and the refresh icon say
  "Searches YouTube online: the song’s title and artist go to YouTube." Settings › About › Your data and
  the README say the same; new texts in all 8 languages.
- **A question goes only to the helper the window showed** (agy round 1 Low): every Ask passes the
  helper the banner names (`ui/model.py` → `ai_helper_shown`) and `ChordsAi.resolve_helper()` sends
  nothing when the helper it finds then is another one (Automatic, e.g. an agent signed in while a local
  LLM was shown as "never leaves this computer"): `HelperChanged`, the window checks the helpers again
  (`ChordsModel.ai_error_text()`) and says "The AI helper changed to <helper>. Ask again to use it." The
  Ask AI page checks the helpers each time it is shown (not while a question runs).
- A legacy `"shared"` helper setting shows as Automatic in the Ask AI and Settings drop-downs
  (`ui/ask_ai_page.py` → `helper_choices()`, `ui/settings_page.py` → `_fill_ai()`; agy round 1 Low).

## 1.4.4 (2026-12-02)

Leftover Lows from the agy reviews of 1.4.3, translations and test isolation:

- **Exports have their own small thread pool** (`ui/export_worker.py` → `write_off_loop()`): the folder
  checks and file writes of every export (PDF + .cho, Notes PDF, rhythm JSON) run in a pool of at most 2
  threads instead of asyncio's shared default pool, so a hung export folder can no longer hold up other
  background work (the AI helper check, rhythm downloads …). While 2 exports are still being written,
  another one is refused at once with the notice "Another export is still being written; try again in a
  moment." instead of queueing behind them.
- **Opening Settings during an Ask AI question starts no new AI helper check** (`ui/settings_page.py` →
  `ChordsSettingsPage.__init__`): the page shows the helpers the window already knows; a check that is
  already running is still joined, and Refresh works again when the question ends.
- **Deeply nested JSON is malformed input, not a crash** (`chords/library.py` → `_loads()`: entry.json,
  analysis.json, practice.json, categories.json; `chords/engine.py` → `EngineProtocol.parse_line()`): a
  library file nested too deeply is skipped like any other broken file, such an engine output line is
  ignored.
- `plugin_ai.py` synced with the shared library (1f1692f): `first_json()` treats too deeply nested JSON in
  an agent reply as "no JSON answer" (ValueError, not RecursionError) and tries at most 256 starting
  points, so a hostile reply cannot make the search quadratic.
- **Settings › About › Your data names the YouTube search**: when Ask AI writes out a song, when you open
  such a song without audio, or on Find videos & streams, the song's title and artist are searched on
  YouTube (as the README already said); in all 8 languages.
- Translations regenerated from Maprisma Chords' catalogs (`tools/gen_translations.py --check` passes
  again; Dutch "Helper" is now "Assistent", Polish "Automatic" "Automatyczny", as in Maprisma Chords).
- README Maintainer notes name `export_writer()`, `export_notes_writer()` and `ui/export_worker.py`.
- Tests: the UI test classes that install GLib's asyncio policy put the default one back afterwards
  (`tests/ui_shell/helpers.py` → `use_glib_policy()`), so the ui_shell tests pass in any module order.

## 1.4.3 (2026-12-01)

Open Lows from the agy reviews of 1.4.2:

- **Settings snap back when a setting cannot be saved** (`ui/app.py` → `ChordsApp.set_setting()`,
  `ui/model.py` → `ChordsModel.set_setting()`, `ui/settings_page.py` → `ChordsSettingsPage.set()`):
  `set_setting` now says whether the setting was saved and tells the model's listeners either way, and
  Settings rebuilds its rows from the stored settings after a failed save, so every drop-down (Language,
  Corners, Note names, Paper, Timeline interval, Note capture …) and switch shows the stored value again;
  the Ask AI page's Helper follows too.
- **Settings › AI › Refresh is greyed out while an Ask AI question runs** (`ui/settings_page.py` →
  `_on_refresh_clicked()`, `_sync_appearance()`), as on the Ask AI page; a click that slips through is ignored.
- **Exports write off the GTK main loop** (new `ui/export_worker.py`; `ui/pdf_export.py` → `export_sheet()`,
  `ui/notes_pdf.py` → `export_notes_pdf()` / `notes_writer()`, `ui/model.py` → `export_writer()` /
  `export_notes_writer()`, `ui/library_page.py` → `LibraryPage.export_rhythm()`, `ui/rhythm_page.py` →
  `RhythmPage.export_to_path()`): the PDF, ChordPro and JSON are made from the open song on the loop, then
  the export folder checks and the file writes run in a worker thread; the "Saved as …" or error notice
  comes back on the loop. A slow or hung folder no longer freezes the window.
- `plugin_ai.py` synced with the shared library (e807040): malformed local-LLM replies (non-ASCII status
  or length digits, deeply nested JSON) stay an AskError, only an existing systemd user unit is started,
  a timed-out agent's whole process group is killed, and a FIFO or foreign run-log lock is skipped instead
  of blocking.
- CHANGELOG 1.4.1: the example agents name Antigravity CLI instead of Gemini (plugin_ai has no Gemini helper).
- **Deeply nested JSON is malformed input, not a crash** (`chords/rhythm.py` → `_loads()`,
  `chords/ai/prompts.py` → `first_json_object()`): a rhythm file or download nested too deeply is refused
  with the usual "could not import" notice, and such an agent reply counts as "no JSON object".
- **Ask AI › "Don't show again" survives a settings file that cannot be saved** (`ui/model.py` →
  `ChordsModel.close_token_hint()` goes through `set_setting()`): a notice instead of an error, and the
  hint is closed for this run.

## 1.4.2 (2026-12-01)

Listing and documentation update, plus small review fixes:

- New `preview.png` and `docs/screenshots/` (Sheet with the chord preview, Practice, Library, Tuner in Chromatic
  mode with a ukulele, Rhythm, Ask AI with the Helper drop-down) and a new manifest description that names the
  tuner modes and the Ask AI helper choice.
- README: the Ask AI page's Helper drop-down and Refresh button, the export folder checks (an existing folder is
  never chmod'ed; links, other owners and group/world-writable folders are refused; files are created relative to
  the open folder), gzip answers of rhythm-pack downloads (inflated with the same 512 KiB cap), the extra refused
  address ranges, and the Sheet's chord preview / Practice count-in clicks under *Sound output*; the engine's
  2 MiB request-line limit (the window still sends at most 64 KiB).

Review fixes (agy):

- Practice count-in: beats 2…N now send the engine's `click` kind (`click_beat` was refused by the protocol
  check, so only beat 1 sounded) (`ui/model.py` → `preview_count_in_click()`, `ui/practice_page.py`).
- Settings › AI: the helper choice is greyed out while a question runs (as on the Ask AI page); a helper id up
  to plugin_ai's 161 characters can be saved; a setting that could not be saved puts the selectors back.
- Tuner: Chromatic matching ignores frequencies outside 1 Hz–100 kHz; the export-folder hint quotes the path
  for the shell.

## 1.4.1 (2026-12-01)

- **Direct AI Helper & Local LLM selector on the Ask AI page** (`ui/ask_ai_page.py`, `ui/model.py`, `ui/settings_page.py`):
  - Added a compact **Helper** dropdown (`ask-ai-helper-select`) right at the top of the Ask AI page listing
    `Automatic (<resolved helper>)`, every ready CLI agent (e.g. Claude Code, Codex, Antigravity CLI, pi), and every
    ready local LLM (`Ollama · <model> (Local)`, `Local LLM · <model> (Local)` (llama-server), `LM Studio · <model> (Local)`,
    `pi · <model> (Local)`).
  - Added a **Refresh** icon button beside the dropdown to re-probe running local LLMs and installed agents on demand.
  - Selecting a helper persists `ai_helper` immediately via `model.set_setting("ai_helper", helper_id)`, stays
    in live sync with Settings › AI, refreshes the token-usage hint banner right away, and stays disabled while
    an Ask is running (`model.ai_busy`).
  - Updated all 8 interface languages.

## 1.4.0 (2026-12-01)

Parity with Maprisma Chords 1.7.0 plus deep-review security, accessibility, contrast and protocol fixes:

- **Audible Chord Preview ("Hear this chord")** on Sheet (`ui/sheet_page.py`, `ui/model.py`): clicking the
  speaker button in the chord fingering preview strums the displayed voicing (respecting capo, transpose,
  Open/Barre voicing, piano/bass chord tones, and concert pitch A4) through the engine.
- **Audible Practice Count-In** (`ui/practice_page.py`, `ui/model.py`): each count-in beat plays a woodblock
  click (accented on beat 1, regular click on beats 2..N) before playback begins.
- **Chromatic Mode + Ukulele in Tuner** (`chords/tuner.py`, `engine/tone.py`, `ui/tuner_page.py`,
  `ui/tuner_painter.py`): added **Ukulele** (Standard `G4 C4 E4 A4` + Low-G `G3 C4 E4 A4`) with a 2+2
  headstock and nylon reference tone, plus a **Chromatic** toggle alongside `Auto` that tracks any pitch
  across the full 28–1400 Hz range.
- **Hands-Free Sheet Auto-Scroll** (`ui/sheet_page.py`): compact **Auto-scroll** toggle and speed selector
  (`Slow`, `Medium`, `Fast`) in the Sheet toolbar; smoothly advances the sheet and stops automatically on
  manual scroll, Esc, editing, switching songs or leaving the page.
- **Engine & protocol parity:** raised engine stdin `MAX_LINE` from 64 KiB to 2 MiB (`engine/protocol.py`)
  (the window itself still sends at most 64 KiB per request and leaves long chord/section lists out of the
  band request), and aligned Rhythm `MAX_SWING` to `0.5` (`engine/rhythm.py`).
- **Security & export hardening:**
  - Export folder handling (`chords/files.py`, `ui/model.py`, `ui/library_page.py`, `ui/notes_pdf.py`) no
    longer silently `chmod 700`s existing user directories; opens with `O_DIRECTORY | O_NOFOLLOW`, verifies
    owner UID and non-group/world-writable mode via `fstat` (refusing shared directories with an actionable
    `chmod 700` message), uses a bounded `O_EXCL` retry loop, rolls back `.pdf` via `dir_fd` + inode check
    if companion `.cho` creation fails, and strips `\x7f-\x9f` and invisible/bidi characters (e.g. U+202E)
    consistently while keeping spaces and UTF-8 letters.
  - Rhythm-pack URL downloads (`chords/rhythm.py`) add bounded streaming gzip decompression (512 KiB cap on
    both wire and inflated bytes; unknown `Content-Encoding` rejected), block `192.88.99.0/24`, `2001::/23`
    and `3fff::/20`, and send `User-Agent: OmarchyChords/1.4`.
  - Fixed `ui_util.clipboard_text()` returning `""` instead of `None` on oversized (> 8 KiB) clipboards.
  - Gated `CHORDS_NOTIFY_LOG` on `self.offscreen` with `O_NOFOLLOW` (`ui/app.py`).
- **Accessibility, contrast & UI polish:**
  - Added true WCAG `on_color()` helper (`ui/theme.py`, crossover luminance ~0.179) and applied it across
    `on_primary`, `on_secondary`, `on_tertiary`, `on_error`, `.chords-filled.chords-running`,
    `.chords-danger-filled`, Rhythm pads/headers, Tuner badges, Help previews and chord diagrams.
  - Added `:focus-visible` keyboard outlines for buttons, nav items, chips, dropdowns, switches, checkboxes
    and rhythm pads.
  - Fixed Tuner mic error banner to use `chords-card-error` and added `.chords-running` styling for the
    active Tuner Listen button.
  - Updated Help (added Tuner card, Tuner shortcuts `1…6` / `Space` / `R`, and 40 %–120 % speed text),
    Ask AI (`hardest_chord` now checks `shape_for(c).barre`), About › Your data (mentions `rhythms/`,
    optional web rhythm packs and local-only Tuner mic), and all 8 interface languages.

## 1.3.2 (2026-11-30)

- **The last stop paths go through the live engine** (`ui/model.py` → `_live_engine()`): cancelling a
  recording right after it started, stopping a recording (Listen) and Practice's pause (also the one
  that stops a start that came too late) no longer start a new engine process when the engine has ended.
  A recording whose engine ended says "The audio engine stopped" instead of asking a fresh engine for it.

## 1.3.1 (2026-11-30)

- **Rhythm-pack download:** the deadline watchdog forgets a connection right before it is closed and
  shuts a connection down only under its lock, so at the deadline it can never touch a socket number
  that was closed meanwhile and handed to another connection (`chords/rhythm.py` → `_DeadlineWatchdog`).
- **No engine restart for a stop:** stopping the reference tone, the tuner's microphone or the rhythm,
  cancelling a melody job or an import and pausing on close go only to an engine whose process runs; an
  engine that ended (crash, PipeWire restart) is no longer started again just to be told to stop. The
  reference tone is stopped only while one plays (`ui/model.py` → `_live_engine()`).

## 1.3.0 (2026-11-30)

Brings Maprisma Chords 1.5.0–1.6.2 over: time signatures, the Beat lane, a **Tuner** and **Rhythm** practice.
The library and preset files are the same as Maprisma Chords', so a library folder works in both apps.

- **Time signature detection:** the analysis (`engine/analysis/meter.py`) finds 2/4, 3/4, 4/4, 5/4, 6/8, 7/4
  and 7/8 from beat-synchronous chroma, chord-change periodicity and drum/onset autocorrelation, and lines
  Beat 1 up with the detected bar. The time signature (e.g. `5/4 ▾`) on the Sheet and in the Beat lane
  header can be changed for any song (stored in its `practice.json`); Beat, Practice, notation and the
  Notes PDF follow it.
- **Beat lane in Practice:** bar numbers, Beat 1 marks, beats and `&` off-beats, a BPM badge with a beat
  meter and a "What is a beat?" explanation. It is on and second (under Chords) by default
  (Settings › Beat timeline). The timeline grids line their bars up with the detected downbeats.
- **Hideable Practice sidebar:** Hide sidebar / Show sidebar next to the Stack/Split toggle gives the lanes
  the full width (remembered).
- **Tuner** (new page, `Ctrl+4`, also without a song): Guitar, Violin and Bass (4 and 5 strings) with an
  animated headstock, scroll or tuning keys, a cents gauge (−50 … +50 ¢), a lock-in mark after a steady
  note and per-string "Tuned ✓". Tunings: Standard, Drop D, Half-step down, Open G, DADGAD, Cross A, GDAD
  and the bass ones; concert pitch A4 430–450 Hz (432 / 440 / 442 presets); Auto or manual string;
  reference tones per string (plucked guitar, bowed violin, deep bass); keys `1`–`6`, Space, `R`. The
  microphone is listened to only after **Listen (Mic)** or Space (YIN pitch detection in the engine process,
  default PipeWire/Pulse source); pressing it again, leaving the page or hiding the window stops it and any
  tone.
- **Rhythm** (new page, `Ctrl+5`): a sample-accurate rhythm player in the engine with synthesized drums,
  clicks and guitar strums (`D` / `U` / `X`) on the song's chords, swing, count-in, Speed Trainer (tempo
  ramp), Tap Tempo (`T`), a groove wheel and a strumming hand, and a 5-lane step sequencer.
  - 14 built-in grooves (Basic Rock, Campfire Folk, Blues Shuffle, Take Five 5/4, Waltz 3/4, 6/8 Folk,
    Reggae, Bossa Nova, Funk 16ths, Odd 7/8 …) and **10 percussion kits** (Acoustic, Cajón & Shaker, Latin,
    Jazz Brushes & Ride, Electronic 808, Woodblock, Tabla & Manjira, Djembe & Shekere, Darbuka & Riq,
    Taiko & Hyōshigi), switchable while it plays.
  - **Extract rhythm** from a song (Beat lane header or the song's ⋮ menu), Save As, and `.rhythm.json`
    import and export (never over an existing file in `~/Documents/Chords`; the Rhythm page's export replaces
    only your own regular file, through a private temp file); four built-in starter packs and an optional
    **HTTPS URL import** with one 15 s deadline, a 64 KiB header and 512 KiB body cap and public addresses
    only (see *Maintainer notes*).
  - **Library › Rhythms** next to Songs: mini groove strips, source and favourite filters, play, delete with
    Undo, export.
  - **Ask AI › Rhythm & groove:** answers can carry a playable preset (Audition, Save to Library,
    Save & Practice).
- **Pages:** Tuner and Rhythm come after Practice, so Ask AI is now `Ctrl+6`, Help `Ctrl+7` and Settings
  `Ctrl+8` (Help › Keyboard shortcuts says so). Help has Tuner and Rhythm cards.
- New texts in all 8 languages.

## 1.2.0 (2026-11-29)

- **Library: filter and group by artist, style and your own categories** (the same feature and on-disk format
  as Maprisma Chords 1.4.0, so a library folder works in both apps).
  - Three drop-downs, **Artist**, **Style** and **Category** (All, or a value with its song count), combine with
    the search and the filter chips and are remembered; a remembered value no song has any more is cleared.
  - **Group by** None / Artist / Style / Category: one collapsible group card per artist, style or category
    (A–Z, categories in your order, "No …" last; a song in two categories shows in both). Folded cards are
    remembered. A card with more than 8 songs scrolls on its own, with a visible scrollbar.
  - Big libraries stay fast: rows are built a few at a time after the first screen, folded cards build none,
    and a big card builds its rows as it scrolls. A song's ⋮ menu is built when it opens.
  - **Style…** in a song's ⋮ menu: 20 built-in styles shown in your language, or your own text (up to 40
    characters). An imported file's genre tag becomes the style ("Hard Rock" → Rock, "R&B" → Soul / R&B, an
    unknown genre as it is); Ask AI's song look-up suggests one from the built-in list.
  - **Categories…** in the ⋮ menu (with "New category…" right there) and **Manage categories…** in the
    Category drop-down: add, rename, colour (11 colours), reorder and delete (asks first, says how many songs
    lose it). Stored in `<library>/categories.json` (at most 200; 20 per song); a broken file reads as no
    categories and is left alone until you change them.
  - New texts in all 8 languages.
- **Library follows changes made outside** (`chords-core` in a terminal, Maprisma Chords on the same library):
  coming back to the window after the focus was elsewhere, or showing it again from the bar icon, reads the
  library again (at most once a second, with one more read at the end; never while an import runs, which reads
  it when it ends); a second start with words (`--song`, `--page`, a file) always does. A row of a song deleted
  outside goes on any action (open, Practice, star, Delete, Remove audio, Find the chords again) and never opens
  or exports the song open before, nor the deleted song still in memory: opening it says it is no longer in the
  library. A category deleted outside says "This category no longer exists" in your language.
- **Engine:** the `load` reply has an optional `genre` (a local file's genre tag, at most 80 characters).
- **CLI:** `library list --artist/--style/--category/--group`, `library style`, `library categories` and
  `library category list|add|rename|color|delete`.

## 1.1.0 (2026-11-29)

- **Practice speed range** (Settings › Practice and export): **50–100 % (normal)**, the default as before, or
  **40–120 % (wide)**: slower for hard passages, faster to push yourself, the pitch stays the same. The wide
  range has the presets 40, 50, 75, 100 and 120 %; the 5 % steps, [ / ] and − / + keys and the BPM label
  follow the chosen range, and Default speed offers 40 and 120 % with it. Back on normal, every speed plays
  within 50–100 % (a song saved at 45 % plays at 50 %, a Default speed of 120 % starts at 100 %) while the
  song's practice file and the setting keep their own value, so switching to wide again brings it back.
- **Engine:** the `speed` command takes a factor from 0.4 to 1.2 (was 0.5 to 1.0), the same range as Maprisma
  Chords' engine; the A–B loop and the position events work above 100 % too.

## 1.0.0 (2026-11-29)

First public release on the Omarchy Plugin Marketplace: a Python, GTK 4 and GStreamer port of
[Maprisma Chords](https://github.com/maprisma/chords) 1.2.9 as an Omarchy plugin.

- **Import:** audio files (WAV, FLAC, MP3, OGG, Opus, AAC, M4A) by drop, Open audio file…, paste or "Open with
  Chords" from the file manager; YouTube links (our own Innertube client, HTTPS to YouTube hosts only);
  **Listen** records what the desktop plays; pasted chord sheets (ChordPro or chords above the words); Ask AI
  for a song by title and artist.
- **Analysis** in a separate engine process, in pure Python: tuning, beats, key, chords, melody and solo
  sections, bass and drums. Instrument detection runs the original EfficientAT model when the optional
  `python-onnxruntime-cpu` is installed, else a built-in classifier.
- **Sheet:** guitar, piano and bass diagrams, Easy capo, Capo, Transpose, Reduce chords, Main chords only,
  ½× / 2× tempo, ChordPro editor with live preview, PDF and ChordPro export, and a Notes PDF (notation and
  tab) per instrument.
- **Practice:** synced chord, solo, notation, bass and drums lanes or one big chord, next-chord countdown,
  beat dots and strum pattern, 50–100 % speed with the pitch kept, A–B loop, previous / next phrase,
  count-in, per-instrument mutes, keyboard control.
- **Library** with search, favourites, tags, sort, rename, find again, remove audio, delete with Undo.
- **Ask AI** with an agent that is already signed in (Claude Code, Codex, pi and others) or a local LLM
  (llama.cpp, Ollama, LM Studio); automatic until switched off, a question is only sent on a click, cost hint
  on the Ask AI page, chords and structure only (never lyrics).
- **Window:** bar icon (left: open/hide, right: Practice of the last song, middle: Settings; green while
  playing or listening), app-launcher entry (opt-in: the Library asks once, nothing is written before **Add**; managed files only), F12 screenshots, 8 languages,
  light/dark and corners following the Omarchy theme, icon rail in narrow windows.
- **Hardening for the marketplace review:** every clipboard paste and drop from another program (the window's
  and the text fields') is read with a size and time limit instead of GTK's unbounded handlers; the song title
  in the bar tooltip carries no markup or control characters; the unused vendored `plugin_costs.py` was
  removed. All capabilities are listed in the README's *Maintainer notes*.
