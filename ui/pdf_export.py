"""Export PDF (port of pdf_export.dart, drawn with cairo + Pango).

Title, key/capo/tempo line, a diagram of every chord, then the lead sheet bars or the chords
over the lyrics in monospace, the detected solos as tab, on A4 or Letter. The .cho goes next to
it (``model.export``) in ``~/Documents/Chords``.
"""

from __future__ import annotations

import io
import os

import cairo
import gi

gi.require_version("PangoCairo", "1.0")
from gi.repository import PangoCairo  # noqa: E402

from ui.chord_diagram import (DiagramLayout, chord_name, circle, duration_label, key_name, layout_size, line,  # noqa: E402
                              set_color, shape_for, text_layout, tr, trf)

#: Characters in a PDF tab line: the page's width in 9 pt monospace.
PDF_TAB_WIDTH = 88

PAPER = {"a4": (595.28, 841.89), "letter": (612.0, 792.0)}
MARGIN_X, MARGIN_Y = 48.0, 44.0
INK, SOFT, ACCENT = "#1c1c1c", "#6b6b6b", "#1f5fbf"
SANS, MONO = "sans-serif", "monospace"


def pdf_facts(sheet, base, tempo: float | None = None, naming=None) -> list[str]:
    """The line under the title: key, capo and the tempo as shown (half/double time included)."""
    out = []
    if sheet.sounding_key is not None:
        out.append(trf("Key {0}", [key_name(sheet.sounding_key, naming)]))
    if sheet.capo > 0:
        out.append(trf("Capo {0}", [sheet.capo]))
    t = tempo if tempo is not None else base.tempo
    if t is not None:
        out.append(trf("{0} BPM", [int(round(t))]))
    return out


def tab_staves(lines: list[str]) -> list[list[str]]:
    """Tab lines as staves (the empty lines between them dropped)."""
    out: list[list[str]] = [[]]
    for ln in lines:
        if not ln:
            if out[-1]:
                out.append([])
        else:
            out[-1].append(ln)
    return [s for s in out if s]


def lead_sheet_rows(bars, name, per_row: int = 4) -> list[str]:
    """Bars as lead-sheet rows for the monospace PDF: four bars a row, ``| A      | F#m    |``."""
    cells = [" ".join(name(c) for c in b) for b in bars]
    width = 6
    for c in cells:
        width = max(width, len(c) + 2)
    rows = []
    for r in range(0, len(cells), per_row):
        rows.append("| " + "| ".join(c.ljust(width) for c in cells[r:r + per_row]) + "|")
    return rows


def chord_line_for(line_, name) -> tuple[str, str]:
    """The chord line over the lyrics: each name at its offset, pushed right when the one before
    is long (the lyrics get spaces there so the chord stays over its word)."""
    chords = sorted(line_.chords, key=lambda c: c.offset)
    top = ""
    lyric = _graphemes(line_.lyrics)  # offsets count graphemes
    shift = 0
    for c in chords:
        want = c.offset + shift
        if len(top) > want:
            extra = len(top) + 1 - want
            at = max(0, min(c.offset + shift, len(lyric)))
            lyric = lyric[:at] + [" "] * extra + lyric[at:]
            shift += extra
        while len(top) < c.offset + shift:
            top += " "
        top += name(c.chord) + " "
    return top.rstrip(), "".join(lyric)


def split_columns(lines: list[str], max_chars: int, breaks: str = " ") -> list[list[str]]:
    """Lines printed one under the other (a chord line over its lyrics, a lead-sheet row) cut
    into pieces of at most ``max_chars`` characters at the same columns, so the chords stay over
    their words on the page; cut at a break character of the last line where there is one."""
    rows = [_graphemes(x) for x in lines]
    n = max((len(r) for r in rows), default=0)
    if max_chars <= 0 or n <= max_chars:
        return [list(lines)]
    out = []
    at = 0
    guide = rows[-1] if rows else []
    while at < n:
        end = min(n, at + max_chars)
        if end < n:
            cut = None
            for k in range(end, at + max(1, max_chars // 3), -1):
                if k < len(guide) and guide[k] in breaks and all(k >= len(r) or r[k] == " " or r[k] in breaks
                                                                 for r in rows[:-1]):
                    cut = k
                    break
            end = cut if cut is not None else end
        out.append(["".join(r[at:end]).rstrip() for r in rows])
        at = end
        # the next piece starts at a word, not at the space it was cut at
        while at < n and all(at >= len(r) or r[at] == " " for r in rows):
            at += 1
    return out


def _graphemes(text: str) -> list[str]:
    try:
        from chords.formats import split_graphemes
        return list(split_graphemes(text))
    except Exception:
        return list(text)


def _draw_diagram(cr, x: float, y: float, w: float, h: float, chord, left_handed: bool) -> None:
    """The diagram in ink (DiagramLayout's positions, as the window draws it)."""
    shape = shape_for(chord)
    if shape is None:
        return
    lay = DiagramLayout(w, h, shape, left_handed=left_handed)
    cr.save()
    cr.translate(x, y)
    for s in range(6):
        line(cr, lay.string_x(s), lay.top, lay.string_x(s), lay.top + lay.grid_height, INK, .6)
    for i, fy in enumerate(lay.fret_lines):
        line(cr, lay.left, fy, lay.left + lay.grid_width, fy, INK, 2.2 if i == 0 and shape.base_fret == 1 else .6)
    mark = lay.top * .3
    for s in range(6):
        cx, cy = lay.string_x(s), lay.top * .5
        if shape.frets[s] < 0:
            line(cr, cx - mark, cy - mark, cx + mark, cy + mark, INK, .6)
            line(cr, cx - mark, cy + mark, cx + mark, cy - mark, INK, .6)
        elif shape.frets[s] == 0:
            circle(cr, cx, cy, mark, INK, stroke=.6)
    b = shape.barre
    if b is not None:
        from ui.chord_diagram import fill_rrect, _barre_to
        r = lay.dot_radius
        x1, x2 = lay.string_x(b.from_string), lay.string_x(_barre_to(b))
        fill_rrect(cr, min(x1, x2) - r, lay.fret_y(b.fret) - r, abs(x2 - x1) + 2 * r, 2 * r, r, INK)
    for s in range(6):
        if shape.frets[s] <= 0:
            continue
        cx, cy = lay.dot(s)
        circle(cr, cx, cy, lay.dot_radius, INK)
    cr.restore()


class _Flow:
    """Lays blocks out on pages (first pass) and draws them (second pass)."""

    def __init__(self, cr, width: float, height: float):
        self.cr = cr
        self.width = width
        self.height = height
        self.content_w = width - 2 * MARGIN_X
        self.bottom = height - MARGIN_Y - 16  # room for the footer
        self.blocks: list = []  # (height, draw(cr, x, y), keep_with_next)

    def mono_chars(self, size: float, weight: int = 400) -> int:
        """How many monospace characters at ``size`` fit across the page."""
        w = layout_size(text_layout(self.cr, "M" * 20, size, weight=weight, family=MONO))[0] / 20
        return max(8, int(self.content_w // max(1.0, w)))

    def text_block(self, text: str, size: float, color, *, family=SANS, weight=400, italic=False,
                   pad_top: float = 0, pad_bottom: float = 0, wrap: bool = True, keep_with_next: bool = False):
        lay = text_layout(self.cr, text, size, weight=weight, italic=italic, family=family,
                          max_width=self.content_w, wrap=wrap, ellipsize=not wrap)
        _w, h = layout_size(lay)

        def draw(cr, x, y, text=text):
            lay2 = text_layout(cr, text, size, weight=weight, italic=italic, family=family, max_width=self.content_w,
                               wrap=wrap, ellipsize=not wrap)
            set_color(cr, color)
            cr.move_to(x, y + pad_top)
            PangoCairo.show_layout(cr, lay2)
            cr.new_path()
        self.blocks.append((pad_top + h + pad_bottom, draw, keep_with_next))

    def lines_block(self, items, pad_top: float = 0, pad_bottom: float = 0):
        """Lines kept together on one page: (text, size, color, family, weight) each."""
        heights = []
        for text, size, _color, family, weight in items:
            heights.append(layout_size(text_layout(self.cr, text or " ", size, weight=weight, family=family))[1])

        def draw(cr, x, y):
            yy = y + pad_top
            for (text, size, color, family, weight), h in zip(items, heights):
                # never past the right margin (a line too long for the page is cut off with …)
                lay = text_layout(cr, text or " ", size, weight=weight, family=family, max_width=self.content_w)
                set_color(cr, color)
                cr.move_to(x, yy)
                PangoCairo.show_layout(cr, lay)
                cr.new_path()
                yy += h
        self.blocks.append((pad_top + sum(heights) + pad_bottom, draw, False))

    def space(self, h: float):
        self.blocks.append((h, None, False))

    def custom(self, h: float, draw):
        self.blocks.append((h, draw, False))

    def paginate(self) -> list[list]:
        """Blocks on pages; a heading (keep_with_next) goes to the next page with the block after
        it instead of staying alone at the bottom."""
        pages: list[list] = [[]]
        y = MARGIN_Y
        blocks = self.blocks
        for i, (h, draw, keep) in enumerate(blocks):
            need = h
            if keep:
                nxt = next((b for b in blocks[i + 1:] if b[1] is not None), None)
                if nxt is not None:
                    need = h + nxt[0]
            if draw is not None and y + need > self.bottom and pages[-1]:
                pages.append([])
                y = MARGIN_Y
            if draw is None and not pages[-1]:
                continue  # no space at the top of a page
            pages[-1].append((y, draw))
            y += h
        return pages


def build_sheet_pdf(sheet, base, *, paper: str = "a4", left_handed: bool = False, naming=None,
                    tempo: float | None = None, solos=(), title: str | None = None) -> bytes:
    """The PDF of ``sheet`` (as played) for ``base`` (the song as saved); returns its bytes."""
    from ui.sheet_page import sheet_blocks
    played = sheet.played
    width, height = PAPER.get(paper, PAPER["a4"])
    buf = io.BytesIO()
    surface = cairo.PDFSurface(buf, width, height)
    song_title = played.title or title or ""
    try:
        surface.set_metadata(cairo.PDFMetadata.TITLE, song_title or tr("Untitled"))
        if played.artist:
            surface.set_metadata(cairo.PDFMetadata.AUTHOR, played.artist)
        surface.set_metadata(cairo.PDFMetadata.CREATOR, "Chords")
    except (AttributeError, cairo.Error, ValueError, TypeError):
        # an odd title (a NUL byte, an old cairo) only loses the metadata
        pass
    cr = cairo.Context(surface)

    def name(c):
        return chord_name(c, naming)

    flow = _Flow(cr, width, height)
    flow.text_block(song_title or tr("Untitled"), 22, INK, weight=700)
    if played.artist:
        flow.text_block(played.artist, 12, SOFT)
    facts = pdf_facts(sheet, base, tempo=tempo, naming=naming)
    if facts:
        flow.text_block(" · ".join(facts), 10, SOFT, pad_top=4)
    flow.space(14)
    # a diagram of every chord, wrapped in rows
    cells = []
    for c in played.distinct_chords:
        shape = shape_for(c)
        cells.append((c, name(c), shape))
    cell_w, diag_w, diag_h = 46.0, 46.0, 53.0
    per_row = max(1, int((flow.content_w + 12) // (cell_w + 12)))
    for r in range(0, len(cells), per_row):
        row = cells[r:r + per_row]
        name_h = layout_size(text_layout(cr, "A", 10, weight=700, family=SANS))[1]
        fret_h = layout_size(text_layout(cr, "1", 7, family=SANS))[1]
        has_fret = any(sh is not None and sh.base_fret > 1 for _c, _n, sh in row)
        row_h = name_h + diag_h + (fret_h if has_fret else 0)

        def draw_row(cr, x, y, row=row, name_h=name_h):
            for k, (c, label, sh) in enumerate(row):
                cx = x + k * (cell_w + 12)
                lay = text_layout(cr, label, 10, weight=700, family=SANS, max_width=cell_w + 10)
                tw, _th = layout_size(lay)
                set_color(cr, INK)
                cr.move_to(cx + (cell_w - tw) / 2, y)
                PangoCairo.show_layout(cr, lay)
                cr.new_path()
                _draw_diagram(cr, cx, y + name_h, diag_w, diag_h, c, left_handed)
                if sh is not None and sh.base_fret > 1:
                    lay = text_layout(cr, trf("fret {0}", [sh.base_fret]), 7, family=SANS)
                    tw, _th = layout_size(lay)
                    set_color(cr, SOFT)
                    cr.move_to(cx + (cell_w - tw) / 2, y + name_h + diag_h)
                    PangoCairo.show_layout(cr, lay)
                    cr.new_path()
        flow.custom(row_h + 10, draw_row)
    flow.space(6)
    chars = flow.mono_chars(10.5, 700)
    for s in played.sections:
        if s.name:
            flow.text_block(s.name, 11, ACCENT, weight=700, pad_top=8, pad_bottom=4, keep_with_next=True)
        for block in sheet_blocks(s):
            if isinstance(block, list):
                for row in lead_sheet_rows(block, name):
                    for (piece,) in split_columns([row], chars, breaks="|"):
                        flow.lines_block([(piece, 10.5, ACCENT, MONO, 700)], pad_bottom=3)
            elif getattr(block, "comment", None) is not None:
                flow.text_block(block.comment, 10, SOFT, italic=True)
            else:
                top, lyric = chord_line_for(block, name)
                lines = [top, lyric] if block.chords else [lyric]
                pieces = split_columns(lines, chars)
                for k, piece in enumerate(pieces):
                    items = []
                    if block.chords:
                        items.append((piece[0], 10.5, ACCENT, MONO, 700))
                    items.append((piece[-1], 10.5, INK, MONO, 400))
                    flow.lines_block(items, pad_bottom=4 if k == len(pieces) - 1 else 1)
    # the solos as tab under the chords; one stave never splits over two pages
    solos = list(solos or [])
    for i, solo in enumerate(solos):
        head = tr("Solo") if len(solos) == 1 else trf("Solo {0}", [i + 1])
        flow.text_block(f"{head} · {duration_label(solo.start)}–{duration_label(solo.end)}", 11, ACCENT, weight=700,
                        pad_top=10, pad_bottom=4, keep_with_next=True)
        for stave in tab_staves(list(solo.lines)):
            flow.lines_block([(ln, 9, INK, MONO, 400) for ln in stave], pad_bottom=6)
    flow.space(18)
    flow.text_block(tr("Made with Maprisma Chords").replace("Maprisma Chords", "Chords"), 7, SOFT)

    pages = flow.paginate()
    total = len(pages)
    for n, page in enumerate(pages, start=1):
        for y, draw in page:
            if draw is not None:
                draw(cr, MARGIN_X, y)
        # the title shortened with … when it is long; the page number always shows
        end_lay = text_layout(cr, f" · {n}/{total}" if song_title else f"{n}/{total}", 8, family=SANS)
        ew, _eh = layout_size(end_lay)
        x = width - MARGIN_X - ew
        if song_title:
            title_lay = text_layout(cr, song_title, 8, family=SANS, max_width=max(10.0, flow.content_w - ew))
            tw, _th = layout_size(title_lay)
            x -= tw
            set_color(cr, SOFT)
            cr.move_to(x, height - MARGIN_Y + 4)
            PangoCairo.show_layout(cr, title_lay)
            cr.new_path()
            x += tw
        set_color(cr, SOFT)
        cr.move_to(x, height - MARGIN_Y + 4)
        PangoCairo.show_layout(cr, end_lay)
        cr.new_path()
        cr.show_page()
    surface.finish()
    return buf.getvalue()


def home_short(path: str) -> str:
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if home and path.startswith(home + os.sep) else path


def export_sheet(model, settings: dict | None = None):
    """Builds the PDF (and the .cho) of the open song on the GTK loop, writes both in the export
    worker (off the loop, ``model.export_writer``) and then says where. Returns a Task that
    resolves to the PDF's path, or None."""
    from ui.export_worker import finished, write_off_loop
    sheet, base = model.sheet, model.base
    if sheet is None or base is None:
        return finished(None)
    if settings is None:
        settings = getattr(model, "settings", None) or {}
    from ui.chord_diagram import naming_of

    def failed(e):
        model.notice(trf("The PDF could not be saved: {0}", [e]))
        return None
    try:
        solos = model.solo_tabs_for(width=PDF_TAB_WIDTH) if hasattr(model, "solo_tabs_for") else []
        data = build_sheet_pdf(sheet, base, paper=settings.get("paper") or "a4",
                               left_handed=settings.get("left_handed") is True,
                               naming=naming_of(settings.get("note_names")), tempo=getattr(model, "shown_tempo", None),
                               solos=solos, title=getattr(getattr(model, "current", None), "title", None))
        write = model.export_writer(data)
    except Exception as e:  # noqa: BLE001 - shown to the user
        return finished(failed(e))

    def saved(path):
        model.notice(trf("Saved as {0} (and the .cho next to it)", [home_short(path)]))
        return path
    return write_off_loop(write, saved, failed)
