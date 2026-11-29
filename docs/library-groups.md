# Library: filter and group by artist, style and categories (shared spec)

Same feature and SAME on-disk format in Maprisma Chords (Dart/Flutter) and Chords (Python/GTK), so a
library folder works in both apps. Uwe, 2026-11-29: "let the library in both chord apps be filtered by and
groupable by artists, style and categories you can define; each group in scrollable group cards if the
library is getting bigger and harder to manage".

## Data (per song: `entry.json`, new optional keys; unknown keys are kept as before)

- `"style"`: string or absent. Either a built-in style key (`rock`, `pop`, `jazz`, `blues`, `folk`,
  `country`, `latin`, `classical`, `metal`, `reggae`, `soul`, `funk`, `flamenco`, `singer_songwriter`,
  `gospel`, `electronic`, `hiphop`, `world`, `children`, `other`) shown translated, or a user's own style
  text (1–40 characters, trimmed, no control characters). Comparison for grouping is case-insensitive.
- `"categories"`: list of category ids (strings), at most 20, unknown ids are ignored when shown and pruned
  on the next write of that entry.
- Artist stays the existing `"artist"` field (grouping: trimmed, case-insensitive; empty = "No artist").

## Categories (library level: `<library>/categories.json`)

```json
{"version": 1, "categories": [{"id": "c-1a2b3c4d5e6f", "name": "Campfire", "color": "#e0a030"}]}
```
- `id`: `c-` + 12 lowercase hex (random); `name`: 1–40 characters, unique case-insensitively; `color`:
  `#rrggbb` or null (null = theme accent). At most 200 categories. Order in the file = display order.
- Written like the other library files: atomic, 0600, under the library lock; read bounded, no symlinks;
  a broken file reads as no categories (and is not overwritten until the user changes categories).
- Deleting a category removes its id from every song (one locked pass).

## Where style comes from (all optional; the user can always edit)

- Import of an audio file: the file's genre tag, mapped to a built-in key when it matches a known genre name
  (case-insensitive, e.g. "Rock", "Hard Rock" → rock; "R&B"/"Soul" → soul), else kept as own text if it is
  short and printable. Engine `load` reply gets an OPTIONAL extra field `"genre"` (string, ≤ 80 chars,
  only when the file has one) — additive protocol change, documented in the engine README/contract.
- Ask AI song look-up: the prompt's JSON schema gets an optional `"style"` from the closed built-in key list.
- YouTube: nothing (no reliable genre).

## Library page

- **Filter bar** (next to search and the existing chips): three drop-downs **Artist**, **Style**,
  **Category** — each "All" + the values present in the library with counts; they combine (AND) with the
  search text and the existing chips. Choices are remembered in settings (`library_filter_artist`,
  `library_filter_style`, `library_filter_category`; cleared when the value no longer exists).
- **Group by**: None (current flat list, default) / Artist / Style / Category — setting `library_group`
  (`none|artist|style|category`).
- **Grouped view**: one **group card** per group: header with the group name (style translated, category with
  its colour dot), the song count and a collapse chevron; collapsed state remembered per group kind+name
  (setting `library_collapsed_groups`, at most 500 entries). Inside: the song rows as in the flat list.
  **A group card scrolls on its own** when it has more than ~8 rows (fixed max height ≈ 8 rows, its own
  scroll area; the page scrolls between cards). Groups sorted by name (A–Z, "No artist / No style / No
  category" last); within a group the current sort applies. A song with several categories appears in
  each of its category cards. Big libraries: build rows lazily (only for expanded cards / visible rows) so
  1 000+ songs stay fast.
- **Per song** (⋮ menu, and in the editor's song info if it exists): **Style…** (built-in list + own text +
  "None") and **Categories…** (check list of all categories, "New category…" inline).
- **Manage categories…** (from the Category drop-down and Settings › Library if such a section exists):
  add, rename, colour, reorder (up/down), delete (asks; says how many songs lose it).
- Empty states: "No songs in this group" never shown (empty groups are not shown).
- Every new text in all 8 languages.

## CLI (both cores, same commands and JSON as far as the existing CLI style goes)

- `library list --artist <a> --style <s> --category <id|name> [--group artist|style|category]`
- `library style <song-id> <style|none>`
- `library categories <song-id> <id|name>…` (sets the list; `none` clears)
- `library category list | add <name> [--color #rrggbb] | rename <id|name> <new> | color <id|name> <#rrggbb|none> | delete <id|name>`

## Tests (both apps)

Format round-trip and cross-compat (a categories.json + entry.json written by one app's format is read by the
other's — use the exact JSON above as a fixture), validation (names, ids, colours, limits, broken files,
symlink), delete pruning, filters combined with search/chips, grouping incl. multi-category songs and the
"No …" bucket last, genre-tag mapping, AI style field, CLI commands, UI: group cards collapse/remember,
scroll inside a big group (offscreen / widget tests only).
