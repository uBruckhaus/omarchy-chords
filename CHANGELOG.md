# Changelog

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
