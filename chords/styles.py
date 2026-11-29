"""Library styles (``entry.json`` ``"style"``): the built-in keys, own texts, and the mapping of an
audio file's genre tag (port of styles.dart). Shared format with Maprisma Chords: see
docs/library-groups.md.
"""

from __future__ import annotations

import re

__all__ = ["BUILT_IN_STYLES", "BUILT_IN_STYLE_NAMES", "MAX_STYLE_CHARS", "normalize_style", "is_built_in_style",
           "style_key", "style_from_genre"]

#: The built-in style keys, in the order the Style… dialog lists them (stored as these keys, shown
#: translated).
BUILT_IN_STYLES = (
    "rock", "pop", "jazz", "blues", "folk", "country", "latin", "classical", "metal", "reggae", "soul", "funk",
    "flamenco", "singer_songwriter", "gospel", "electronic", "hiphop", "world", "children", "other",
)

#: The English name of each built-in style (the translation key the window shows).
BUILT_IN_STYLE_NAMES = {
    "rock": "Rock",
    "pop": "Pop",
    "jazz": "Jazz",
    "blues": "Blues",
    "folk": "Folk",
    "country": "Country",
    "latin": "Latin",
    "classical": "Classical",
    "metal": "Metal",
    "reggae": "Reggae",
    "soul": "Soul / R&B",
    "funk": "Funk",
    "flamenco": "Flamenco",
    "singer_songwriter": "Singer-songwriter",
    "gospel": "Gospel",
    "electronic": "Electronic",
    "hiphop": "Hip-hop",
    "world": "World",
    "children": "Children's songs",
    "other": "Other",
}

#: The longest own style text.
MAX_STYLE_CHARS = 40

_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f  ]")


def normalize_style(raw) -> str | None:
    """A style value as stored: a built-in key (also when ``raw`` is a key or a built-in's English
    name in any case), or the trimmed own text (1–40 characters, no control characters); None for
    anything else (absent, empty, too long, not a string)."""
    if not isinstance(raw, str):
        return None
    t = raw.strip()
    if not t or len(t) > MAX_STYLE_CHARS or _CONTROL.search(t):
        return None
    low = t.lower()
    if low in BUILT_IN_STYLES:
        return low
    for key, name in BUILT_IN_STYLE_NAMES.items():
        if name.lower() == low:
            return key
    return t


def is_built_in_style(style) -> bool:
    return isinstance(style, str) and style in BUILT_IN_STYLES


def style_key(style: str) -> str:
    """The case-insensitive comparison key of a style (grouping, filtering)."""
    return style.strip().lower()


def _expand(names: str, style: str) -> dict:
    return {n.strip(): style for n in names.split("|") if n.strip()}


# known genre names (lower case, "&" written as "and", "-"/"_"/"." as spaces) → built-in key
_GENRE_TO_STYLE: dict = {}
for _names, _style in (
    ("rock|hard rock|classic rock|soft rock|alternative|alternative rock|alt rock|indie|indie rock|punk|punk rock|"
     "pop punk|grunge|progressive rock|prog rock|psychedelic rock|garage rock|rock and roll|rock n roll|"
     "rock n' roll|rockabilly|blues rock|southern rock|art rock|glam rock|post rock|new wave|britpop|krautrock|"
     "deutschrock", "rock"),
    ("pop|pop rock|dance pop|synthpop|synth pop|indie pop|k pop|kpop|j pop|jpop|europop|teen pop|schlager|"
     "chanson pop|easy listening|top 40|oldies|ballad|power pop", "pop"),
    ("jazz|smooth jazz|bebop|swing|big band|jazz fusion|fusion|acid jazz|vocal jazz|cool jazz|free jazz|gypsy jazz|"
     "jazz manouche|dixieland|ragtime", "jazz"),
    ("blues|delta blues|chicago blues|electric blues|acoustic blues|country blues", "blues"),
    ("folk|folk rock|indie folk|contemporary folk|traditional folk|acoustic|celtic|irish folk|folk pop|volksmusik|"
     "sea shanty", "folk"),
    ("country|bluegrass|americana|country rock|alt country|western|country and western|honky tonk", "country"),
    ("latin|bossa nova|samba|salsa|tango|reggaeton|cumbia|bachata|merengue|latin pop|mpb|son|bolero|mambo|cha cha|"
     "latin jazz", "latin"),
    ("classical|classic|baroque|opera|orchestral|chamber music|symphony|contemporary classical|romantic|"
     "classical guitar|early music|renaissance", "classical"),
    ("metal|heavy metal|death metal|black metal|thrash metal|power metal|metalcore|doom metal|nu metal|"
     "progressive metal|speed metal|symphonic metal", "metal"),
    ("reggae|ska|dub|dancehall|roots reggae|rocksteady", "reggae"),
    ("soul|r and b|randb|rnb|rhythm and blues|neo soul|motown|contemporary r and b|northern soul", "soul"),
    ("funk|disco|p funk|funk rock|jazz funk", "funk"),
    ("flamenco|nuevo flamenco|rumba flamenca|flamenco guitar", "flamenco"),
    ("singer songwriter|singer/songwriter|singersongwriter|liedermacher|chanson|cantautore|cantautor",
     "singer_songwriter"),
    ("gospel|christian|worship|praise and worship|spiritual|spirituals|ccm|christian rock|contemporary christian|"
     "hymns", "gospel"),
    ("electronic|electronica|edm|house|techno|trance|dance|ambient|drum and bass|dubstep|electro|idm|synthwave|"
     "downtempo|trip hop|chillout|lo fi|lofi|industrial", "electronic"),
    ("hip hop|hiphop|rap|trap|gangsta rap|gangsta|grime", "hiphop"),
    ("world|world music|african|afrobeat|afrobeats|indian|bollywood|arabic|klezmer|fado|ethnic|world fusion|balkan|"
     "highlife", "world"),
    ("children's|children|childrens|children's music|childrens music|kids|kids music|kinderlieder|kindermusik|"
     "nursery rhymes", "children"),
    ("other|misc|miscellaneous", "other"),
):
    _GENRE_TO_STYLE.update(_expand(_names, _style))
del _names, _style

# a word inside a longer genre name, checked in this order ("Thrash Metal Rock" → metal first)
_GENRE_WORDS = (
    ("metal", "metal"), ("flamenco", "flamenco"), ("gospel", "gospel"), ("reggae", "reggae"), ("hip hop", "hiphop"),
    ("rap", "hiphop"), ("jazz", "jazz"), ("blues", "blues"), ("soul", "soul"), ("funk", "funk"),
    ("country", "country"), ("folk", "folk"), ("latin", "latin"), ("classical", "classical"),
    ("electro", "electronic"), ("house", "electronic"), ("techno", "electronic"), ("punk", "rock"), ("rock", "rock"),
    ("pop", "pop"),
)


def _genre_form(s: str) -> str:
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[-_.]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def style_from_genre(genre) -> str | None:
    """The style for an audio file's genre tag: a built-in key when it is a known genre name (any
    case, e.g. "Rock", "Hard Rock" → ``rock``, "R&B" / "Soul" → ``soul``; a tag listing several,
    "Rock; Pop", uses the first known one), else the tag itself as own text when it is short and
    printable; None when there is no usable tag."""
    if not isinstance(genre, str):
        return None
    parts = [p.strip() for p in re.split(r"[;,\x00]", genre) if p.strip()]
    if not parts:
        return None
    for part in parts:
        known = _GENRE_TO_STYLE.get(_genre_form(part))
        if known is not None:
            return known
    for part in parts:
        words = f" {_genre_form(part)} "
        for word, style in _GENRE_WORDS:
            if f" {word} " in words:
                return style
    # ID3v1 numbers that were not resolved ("(17)") are no style
    if re.fullmatch(r"\(?\d+\)?", parts[0]):
        return None
    return normalize_style(parts[0])
