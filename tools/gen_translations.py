#!/usr/bin/env python3
"""Make translations/<lang>.json (8 languages, keyed by the English text) from Maprisma Chords'
generated Dart catalogs (packages/maprisma_chords_core/lib/src/translations_generated.dart).

Every original key is kept as it is (the UI ports the original's strings 1:1). For the texts that
name the app or its folders, a second entry with this plugin's name and paths is added
(``Maprisma Chords`` → ``Chords``, ``~/.config/maprisma-chords`` → ``~/.config/omarchy/chords`` …),
so the UI can use the plugin's wording and still be translated. ``en.json`` stays ``{}`` (the
English text is the key). Standard library only, no network.

    tools/gen_translations.py [--source <translations_generated.dart>] [--check]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE = Path("/mnt/Data/Projects/maprisma-chords/packages/maprisma_chords_core/lib/src/"
                      "translations_generated.dart")
LANGUAGES = ("en", "de", "fr", "es", "it", "pt", "nl", "pl")
MAX_SOURCE = 8 * 1024 * 1024

# Applied in this order to keys and values (paths before the app name).
RENAMES = (
    ("~/.local/share/maprisma-chords/library", "~/.local/share/omarchy-chords/library"),
    ("~/.config/maprisma-chords", "~/.config/omarchy/chords"),
    ("~/Documents/Maprisma Guitar Chords", "~/Documents/Chords"),
    ("~/Documents/Maprisma Chords", "~/Documents/Chords"),
    ("~/Pictures/Maprisma Guitar Chords", "~/Pictures/Chords"),
    ("~/Pictures/Maprisma Chords", "~/Pictures/Chords"),
    ("Maprisma Guitar Chords", "Chords"),
    ("Maprisma Chords", "Chords"),
)


def rename(text: str) -> str:
    for old, new in RENAMES:
        text = text.replace(old, new)
    return text


def parse_dart(text: str) -> dict[str, dict[str, str]]:
    """The `const catalogs = <…>{…};` literal of the generator (JSON with `\\$` escapes)."""
    start = text.index(">{", text.index("const catalogs")) + 1
    end = text.rindex("};") + 1
    data = json.loads(text[start:end].replace("\\$", "$"))
    if not isinstance(data, dict):
        raise ValueError("catalogs must be a map")
    for code, catalog in data.items():
        if not isinstance(catalog, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in catalog.items()):
            raise ValueError(f"{code}: catalog must map strings to strings")
    return data


PLUGIN_STRINGS = ROOT / "tools" / "plugin_strings.json"

# Maprisma Chords' texts that promise a question stays on this computer (or call a helper "local"): Chords
# makes no such promise (1.4.10, every send names its destination with a forwarding warning), so they are
# left out of the catalogs, by the English key (also the renamed copies). The plugin's own texts never have them.
NO_LOCAL_PROMISE = re.compile(r"(?i)local LLM|local model|\(local\b|on this PC|this computer|nothing leaves|"
                              r"never leaves?|stays? local|count(?:s|ed)? as local|runs here|or LLM chosen")


def promises_locality(key: str) -> bool:
    return bool(NO_LOCAL_PROMISE.search(key))


def plugin_strings() -> dict[str, dict[str, str]]:
    """The plugin's own texts (not in Maprisma Chords), {lang: {english: translation}}."""
    if not PLUGIN_STRINGS.is_file():
        return {}
    data = json.loads(PLUGIN_STRINGS.read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def build(catalogs: dict[str, dict[str, str]], extra: dict[str, dict[str, str]] | None = None) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for code in LANGUAGES:
        if code == "en":
            out[code] = {}
            continue
        source = catalogs.get(code, {})
        catalog = {k: v for k, v in source.items() if not promises_locality(k)}
        for key, value in source.items():
            renamed = rename(key)
            if renamed != key and renamed not in source and not promises_locality(renamed):
                catalog[renamed] = rename(value)
        for key, value in (extra or {}).get(code, {}).items():
            catalog.setdefault(key, value)
        out[code] = dict(sorted(catalog.items()))
    return out


def encode(catalog: dict[str, str]) -> str:
    return json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--out", type=Path, default=ROOT / "translations")
    parser.add_argument("--check", action="store_true", help="only report whether the files are current")
    args = parser.parse_args(argv)
    with open(args.source, "rb") as handle:
        raw = handle.read(MAX_SOURCE + 1)
    if len(raw) > MAX_SOURCE:
        raise SystemExit(f"{args.source}: too big")
    built = build(parse_dart(raw.decode("utf-8")), plugin_strings())
    stale = []
    for code, catalog in built.items():
        target = args.out / f"{code}.json"
        text = encode(catalog)
        current = target.read_text(encoding="utf-8") if target.is_file() else None
        if current == text:
            continue
        stale.append(code)
        if not args.check:
            args.out.mkdir(parents=True, exist_ok=True)
            temp = target.with_name(f".{target.name}.tmp")
            temp.write_text(text, encoding="utf-8")
            temp.replace(target)
    if args.check:
        print("stale: " + ", ".join(stale) if stale else "current")
        return 1 if stale else 0
    print(f"wrote {len(stale)} catalog(s); " + ", ".join(f"{c} {len(built[c])}" for c in LANGUAGES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
