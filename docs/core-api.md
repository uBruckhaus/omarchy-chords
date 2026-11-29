# chords/ core API (as built by subagent core, 178 tests green)

Rules: snake_case; JSON keys = original; enum `.value` = Dart name (`SectionKind.pre_chorus.value == "preChorus"`);
frozen dataclasses, list fields are tuples; `from_json`/`to_json`/`copy_with(..., clear_*=)`; Dart
FormatException/ArgumentError/RangeError → ValueError.

- chords.files: atomic_private_write(path, text, private_folder=False), atomic_private_write_bytes, make_private_folder,
  read_regular_bytes(path, max_bytes, follow=False, require_owner=False), read_regular_no_follow, write_new_private,
  copy_private_file(src, dest, max_bytes, *, follow=True, private_folder=False, cancel=None) → bool (streams 1 MiB at a
  time, atomic, False = missing/not regular/too big, cancel.is_set() → InterruptedError), FileLock(path) /
  exclusive_lock(path) (non-truncating O_NOFOLLOW 0600 lock file + fcntl.flock, re-entrant in the process, also across
  FileLock objects of the same path). Trailing slashes never hide a final symlink; a NUL in a path is "notFound" /
  None / False for queries and OSError(EINVAL) for writes; temp names are random (secrets) with retry; chmod_path
  pins the inode (O_PATH|O_NOFOLLOW) and only touches directories and regular files.
- chords.paths: ChordsPaths.from_environment(env=None) → home, config, data, settings_file, library_dir, trash_dir,
  exports_dir (~/Documents/Chords), shots_dir (~/Pictures/Chords); ensure().
- chords.theory: NoteNaming.{standard,german,solfege}; Note(pc, prefer_flat) .parse/.try_parse/.name/.spell/.transpose;
  KeyMode; MusicalKey .parse/.try_parse/.transpose/.spell/.prefers_flats; ChordQuality; Chord(root, quality,
  extensions, bass) .parse/.try_parse/.transpose(n, key=None, prefer_flat=None)/.reduce()/.spell(naming=), str(),
  .pitch_classes, .essential_pitch_classes (hashable, == by value).
- chords.shapes: GuitarShapes.shape_for(chord, prefer_open=True), GuitarShapes.all_open_chords() (method),
  GuitarShape(frets, fingers, base_fret, barre=None, is_open=False, bass_omitted=False), Barre(fret, from_string,
  to_string_index, finger=1), standard_tuning.
- chords.song: Song(title, artist, key, capo, tempo, sections, timeline) .played_key/.all_chords/.distinct_chords,
  copy_with, transpose(n, target_key=None, prefer_flat=None), map_chords; SongSection(name, kind, lines) .transpose;
  SongLine(lyrics, chords, comment) — Dart SongLine.comment(text) = SongLine.make_comment(text); ChordPlacement(offset
  in graphemes, chord); SectionKind; TimedChord(start, end, chord=None, label=None, confidence=1.0) .is_no_chord
  .duration; DetectedKey(key, confidence); AnalysisResult(tempo_bpm, key, beats, downbeats, chords,
  tempo_alternatives, melody, band) copy_with(..., clear_key/clear_melody/clear_band).
- chords.formats: detect_format, parse_sheet(text, naming=), ChordPro.parse, ChordsOverLyrics.parse,
  ChordPro.write(song, melody=None, melody_transpose=None (required with melody), tuning, capo, max_fret=15,
  beginner=True, simplify_tempo_bpm=None, bar_starts=(), max_line_width=72), ChordPro.tab_section/format_tab/
  solo_tab_sections/write_solo_tabs, split_graphemes, grapheme_count.
- chords.simplifier.Simplifier (static): simplify(song, max_capo=7, reduce=False, keep_sounding_key=True) →
  SimplifyResult(capo, shift, song, before_score, after_score); chord_difficulty; score_song; from_timeline(timeline,
  beats, downbeats=None, beats_per_bar=4, title, artist, key, tempo); bar_seconds(beats, tempo=None, beats_per_bar=4);
  clean_timeline(timeline, bar_seconds, key=None, min_share=0.04, min_bars=2); main_chords(timeline, bar_seconds, key).
- chords.tab: TabMapper.map(notes, tuning=, capo=0, max_fret=15, beginner=True, transpose=0, phrase_gap_seconds=0.5,
  drop_out_of_range=False), map_simplified, simplify, string_labels; TabNote (.is_playable; Dart TabNote.outOfRange =
  TabNote.make_out_of_range); standard_guitar_tuning.
- chords.melody: Melody(notes, sections, instruments, version, capture) .is_empty/.solo_sections/.has_solo/notes_in/
  notes_for_instrument; MelodyNote(... instrument) .transpose; MelodySection .contains_time; MelodySectionKind;
  note_capture_levels.
- chords.band: BandAnalysis(is_band, instruments, bass, drums) .has_bass/.has_drums; BassNote, BassTabNote,
  map_bass_tab; ViolinNote, map_violin_notes; DrumHit(time, kind: DrumKind{kick,snare,hat}, velocity).
- chords.library: SongLibrary(root_dir, clock=None): generate_id, entry_dir, prepare_entry_dir, get, list(search,
  sort=LibrarySort.added_desc, tag, source, favourite_only), find_by_youtube_id/url, add(*, title, source, id, artist,
  duration_seconds, key, capo, tags, favourite, notes, song, analysis, audio_source_path, keep_audio=True),
  attach_audio_file, rename, set_notes, set_tags, add_tag, remove_tag, set_favourite, toggle_favourite, mark_played,
  read/write_song, read/write_analysis, read/write_practice, audio_file_path, remove_audio, reanalyse(id, engine
  (SYNC: load_file/load_url/analyse), update_sheet=True, beats_per_bar=4, max_seconds=None, capture=None), delete,
  undo_delete, list_trash, purge_from_trash, empty_trash, export_entry, entry_size_bytes, total_size_bytes, lock().
  add(..., max_import_minutes=None, cancel=None): the audio copy streams (bounded memory, may take seconds: call it on
  a worker thread) and is capped by audio_copy_limit_bytes(max_import_minutes) = max(350 MiB, minutes × 60 × 1 MB)
  (None = 30 min); errors unsupported_audio / audio_unreadable / audio_too_large / cancelled (cancel.is_set()); a
  failed add leaves no folder. Every read-modify-write holds lock() (`<root>/.lock`, ignored like `.trash` by both
  apps); add does not hold it while copying. audio_file_path() only returns `audio.<supported ext>` names
  (valid_audio_file_name). undo_delete refuses an unreadable trash folder (not_found, folder stays in the trash).
  LibraryEntry, SongSource(kind: SourceKind{youtube,file,paste,ai,capture}, url, video_id, original_path),
  PracticeState(speed, loop_start, loop_end, progress, transpose, capo, easy, reduce, strum, tempo_factor,
  main_chords, view: PracticeView{timeline,big}; speed kept in 0.4…1.2, .speed_for(range) = as played in
  "normal" / "wide"), valid_practice_speed(v, range="wide"), PRACTICE_SPEED_MIN/MAX, LibrarySort.{added_desc,added_asc,title_asc,title_desc,
  last_played_desc}, LibraryError(code, message), SUPPORTED_AUDIO_EXTENSIONS, extract_youtube_video_id,
  normalize_youtube_url, find_youtube_url, is_youtube_host_url.
- chords.styles: BUILT_IN_STYLES (20 keys), BUILT_IN_STYLE_NAMES, MAX_STYLE_CHARS (40), normalize_style(raw) (key, English
  name → key, own text 1–40 chars, else None), is_built_in_style, style_key (lower case), style_from_genre(genre)
  (known genre → key, else a word inside it, else own text; "(17)" → None).
- chords.library groups (docs/library-groups.md): LibraryEntry.style / .categories (tuple of ids);
  SongLibrary.read_categories() → (list, ok), categories(), categories_file, find_category(id|name),
  add_category(name, color=None), rename_category, set_category_color(id|name, "#rrggbb"|None),
  move_category(id|name, delta), category_song_count(id), delete_category(id|name) → songs that lost it,
  set_style(id, style|None), set_categories(id, ids), list(..., artist, style, category), add(..., style);
  LibraryCategory(id, name, color), parse_categories_json, categories_json_text, valid_category_id,
  normalize_category_name, normalize_category_color (LibraryError invalid_color), MAX_CATEGORIES 200,
  MAX_SONG_CATEGORIES 20, MAX_CATEGORY_NAME_CHARS 40; LibraryGroupBy{none,artist,style,category}.parse,
  artist_key, LibraryGroup(by, key, name, entries, category) .is_none/.collapse_key/.to_json,
  group_entries(entries, by, categories=(), sort_name=None), FacetValue(key, name, count),
  library_facets(entries, categories) → {"artists", "styles", "categories"}, filter_by_facets(entries, artist,
  style, category). Errors: category_not_found, category_exists, invalid_category_name, too_many_categories,
  invalid_style, invalid_color.
- chords.engine (no process): EngineProtocol(max_line_chars) request(cmd, params)→(id, line), feed(chunk)→[("event",
  ev)|("reply", id, dict|EngineError)]; load/melody/band/loop/capture_start/youtube_search params builders, check_seek,
  check_speed (SPEED_MIN 0.4 … SPEED_MAX 1.2); decode_hello/load/analysis/melody/band/videos; ProgressEvent, PositionEvent, CaptureEvent,
  CaptureStoppedEvent, EngineExitedEvent; EngineError, EngineHello, EngineLoadResult, YouTubeVideo; timeout_for,
  COMMAND_TIMEOUTS; FakeEngine (sync); constants DEFAULT_MAX_IMPORT_MINUTES, MAX_IMPORT_MINUTE_CHOICES,
  DEFAULT_CAPTURE_SECONDS, MAX_CAPTURE_SECONDS, CAPTURE_STOP_REASONS. EngineLoadResult.genre (optional, ≤ 80
  chars, MAX_GENRE_CHARS).
  Timeouts of long jobs (CR H1): ProgressWatchdog(cmd, idle=None, clock=time.monotonic) for load/analyse/melody/band =
  an idle timeout, "IDLE_TIMEOUTS[cmd] seconds without progress" (load 120 s, analyse/melody/band 240 s), counted
  from the request and reset by note(ProgressEvent) when the stage belongs to cmd (PROGRESS_STAGES: load =
  download/decode, the analysis commands = analyse/melody/band) and is new or its fraction rose; remaining() → seconds
  left (0 = timed out: send cancel, fail the request), .expired. idle_timeout_for(cmd) → float | None.
  request_timeout(cmd, duration_seconds=None) for commands without progress: timeout_for(cmd), plus 6 s per minute
  of audio for capture_stop (recording length) and set_mix (track length), capped at 120 min.
  loop_params refuses bools and ±Infinity.
- chords.settings: SettingsStore(path=None, env=None) .read/.set(key, v)/.load()→Settings/.save; SETTING_DEFAULTS
  (Dart keys + ai_enabled False, ai_helper ''). set/save hold SettingsStore.lock() (`.settings.json.lock` next to the
  file, folder must be a real private 0700 folder); save() raises ValueError on an invalid known value and drops an
  optional list removed from extra; NaN/Infinity in the file = unreadable file (defaults), as Dart's jsonDecode.
  practice_speed_range "normal" (50–100 %) | "wide" (40–120 %): PRACTICE_SPEED_RANGES, practice_speed_limits(range),
  clamp_practice_speed(f, range), DEFAULT_SPEED_CHOICES; default_speed 40 | 50 | 75 | 100 | 120 (the file keeps
  it; under "normal" it shows and plays clamped into 50–100).
- chords.i18n: tr(text, *values, **named) (no args → unchanged template), trf(text, values), trn(one, other, count,
  *values), configure_language(setting, env=None), set_language, language(), LANGUAGES, system_language.
- chords.ai.ask_ai: ChordsAi(helper=lambda, enabled=lambda, runner=None, web=False) blocking .lookup_song(title,
  artist) → SongLookupResult(.to_song(title, artist), .style: a built-in style key or None), .check_detection(timeline, key, tempo_bpm) →
  CheckDetectionResult(.apply_to(timeline)), .beginner_tips(chords, key, tempo_bpm, capo) → BeginnerTipsResult,
  .guitar_coach(question, ...), .list_helpers(), .resolve_helper(), .cancel(); AskError, prompts.FormatError;
  run_in_background(func, done, *a) — done runs on the worker thread → wrap in GLib.idle_add; helper_states().
