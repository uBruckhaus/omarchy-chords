"""The open song (port of sheet_page.dart).

A diagram of every chord (guitar, piano or bass, switchable live), then the chords bar by bar
(a lead sheet) or above the words. The toolbar makes it easier (Easy, Capo, Transpose, Reduce
chords, Main chords only, ½× 1× 2×); Edit opens the ChordPro text beside a live preview; Ask AI
checks the detection or gives tips; Export PDF; Practice. Clicking a chord opens the fingering
preview at the bottom.
"""

from __future__ import annotations

import inspect
import math
import re
import time

from gi.repository import GLib, Gtk

from ui.bass_diagram import BASS_STRING_NAMES, bass_shape_for_chord
from ui.chord_diagram import (text_accent, ChordDiagram, chord_name, color_scheme, key_name, naming_of, shape_for, to_hex, tr,
                              trf, duration_label)
from ui.piano_diagram import PianoChordDiagram, piano_keys_for_chord, piano_notes_readout
from ui.timeline_view import (SPACE_LG, SPACE_MD, SPACE_SM, SPACE_XL, SPACE_XS, WrapBox, _icon_button, _label, call,
                              clear_box, diagram_for, listen, segmented, unlisten)

# --- logic (tests use these directly) ------------------------------------------------------------

_GUITAR_OPEN_MIDI = (40, 45, 50, 55, 59, 64)   # E2 A2 D3 G3 B3 E4
_BASS_OPEN_MIDI = (28, 33, 38, 43)             # E1 A1 D2 G2
AUTOSCROLL_SPEEDS: tuple[tuple[str, str, float], ...] = (
    ("slow", "Slow", 18.0),
    ("medium", "Medium", 34.0),
    ("fast", "Fast", 56.0),
)


def chord_preview_freqs(chord, *, mode: str = "guitar", shape=None, capo: int = 0, a4_hz: float = 440.0) -> list[float]:
    """Sounding frequencies (Hz, low to high, at most 6) for ``chord`` in the chosen diagram mode,
    respecting capo, displayed Open/Barre guitar voicing, and concert pitch A4."""
    a4 = float(a4_hz) if isinstance(a4_hz, (int, float)) and not isinstance(a4_hz, bool) and 430.0 <= float(a4_hz) <= 450.0 else 440.0
    capo_shift = max(0, int(capo or 0))
    midis: list[int] = []
    if mode == "piano":
        midis = [48 + k + capo_shift for k in piano_keys_for_chord(chord)][:6]
    elif mode == "bass":
        bshape = bass_shape_for_chord(chord)
        if bshape is not None:
            for i, fret in enumerate(bshape.frets[:4]):
                if fret >= 0:
                    midis.append(_BASS_OPEN_MIDI[i] + fret + capo_shift)
        if not midis:
            midis = [36 + chord.root.pitch_class + capo_shift]
    else:
        gshape = shape if shape is not None else shape_for(chord)
        if gshape is not None:
            for i, fret in enumerate(list(gshape.frets)[:6]):
                if fret >= 0:
                    midis.append(_GUITAR_OPEN_MIDI[i] + fret + capo_shift)
        if not midis:
            midis = [48 + k + capo_shift for k in piano_keys_for_chord(chord)][:6]
    freqs = [round(a4 * (2.0 ** ((m - 69) / 12.0)), 3) for m in midis]
    return [f for f in freqs if 25.0 <= f <= 2000.0][:6]


def _fire(fn, *args, **kw) -> None:
    if not callable(fn):
        return
    try:
        res = fn(*args, **kw)
        if inspect.iscoroutine(res):
            try:
                from ui.model import spawn
                spawn(res)
            except Exception:  # noqa: BLE001
                res.close()
    except Exception:  # noqa: BLE001
        pass


def bars_per_row(width: float) -> int:
    """Bars in a row of the lead sheet: four, two on a narrow page."""
    return 2 if width < 520 else 4


def diagram_width(page_width: float) -> float:
    """The diagram row's diagrams: large enough for beginners, smaller on a narrow page."""
    return max(96.0, min(140.0, page_width / 7 - SPACE_LG))


def _kind_name(kind) -> str:
    return f"{getattr(kind, 'name', kind)}".lower().split(".")[-1]


def line_has_lyrics(line) -> bool:
    try:
        from ui.core_bridge import line_has_lyrics as shell
        return shell(line)
    except Exception:
        return line.comment is None and line.lyrics.strip() != ""


def sheet_blocks(section) -> list:
    """A section as blocks: lines with words (or comments) stay lines; runs of chord-only lines
    become bars (lists of chord lists). In a grid section (made from a detection) each line is a
    bar; elsewhere a line of three or more chords is one bar per chord, a shorter one a bar."""
    out: list = []
    bars = None
    grid = _kind_name(section.kind) == "grid"
    for ln in section.lines:
        is_comment = ln.comment is not None
        if is_comment or line_has_lyrics(ln) or not ln.chords:
            bars = None
            if is_comment or line_has_lyrics(ln):
                out.append(ln)
            continue
        if bars is None:
            bars = []
            out.append(bars)
        chords = [c.chord for c in ln.chords]
        if grid or len(chords) < 3:
            bars.append(chords)
        else:
            bars.extend([c] for c in chords)
    return out


def line_pieces(line) -> list[tuple]:
    """Words with the chord that starts on them: (chord or None, word) pieces of a lyric line."""
    try:
        from chords.formats import split_graphemes
        g = list(split_graphemes(line.lyrics))
    except Exception:
        g = list(line.lyrics)
    pieces: list[tuple] = []
    chords = sorted(line.chords, key=lambda c: c.offset)

    def words(part: str, chord) -> None:
        ws = [w for w in re.findall(r"\S*\s*", part) if w]
        if not ws:
            if chord is not None:
                pieces.append((chord, " "))
            return
        for i, w in enumerate(ws):
            pieces.append((chord if i == 0 else None, w))

    n = len(g)
    if not chords or chords[0].offset > 0:
        words("".join(g[:n if not chords else max(0, min(chords[0].offset, n))]), None)
    at = 0
    for i, c in enumerate(chords):
        frm = max(0, min(c.offset, n))
        to = max(frm, min(chords[i + 1].offset, n)) if i + 1 < len(chords) else n
        at = to
        words("".join(g[frm:to]), c.chord)
    if at < n and chords:
        words("".join(g[at:]), None)
    return pieces


def tempo_tip(model, factor: float, what: str) -> str:
    base = getattr(getattr(model, "base", None), "tempo", None)
    alts = list(getattr(getattr(model, "analysis", None), "tempo_alternatives", None) or [])
    if base is None:
        return what
    bpm = round(base * factor)
    heard = any(abs(a - base * factor) < 1.5 for a in alts)
    return trf("{0}: {1} BPM (the engine heard this too)", [what, bpm]) if heard else trf("{0}: {1} BPM", [what, bpm])


def tempo_choice(model) -> Gtk.Widget:
    """Half time / as detected / double time for the beat grid and the tempo shown; per song."""
    box = segmented(
        [(.5, "½×", None, tempo_tip(model, .5, tr("Half time"))),
         (1.0, "1×", None, tempo_tip(model, 1, tr("As detected"))),
         (2.0, "2×", None, tempo_tip(model, 2, tr("Double time")))],
        float(getattr(model, "tempo_factor", 1.0) or 1.0),
        lambda v: call(getattr(model, "set_tempo_factor", None), v), name="tempo-factor")
    box.set_valign(Gtk.Align.CENTER)
    return box


TempoChoice = tempo_choice


def _time_signature_presets() -> tuple:
    from ui import core_bridge as core
    ts_cls = getattr(core, "TimeSignature", None)
    return tuple(getattr(ts_cls, "PRESETS", ()) or ()) if ts_cls is not None else ()


def time_signature_choice(model) -> Gtk.Widget | None:
    """The open song's meter (``Auto (4/4)``, ``4/4``, ``3/4``, ``5/4``, ``6/8``, …): a pill that sets
    the per-song override (`model.set_time_signature`); bars, beat dots, notation and the Notes PDF
    follow it. None when the model has no meter (an old core)."""
    presets = _time_signature_presets()
    setter = getattr(model, "set_time_signature", None)
    if not presets or not callable(setter):
        return None
    det = getattr(model, "detected_time_signature", None)
    override = getattr(model, "time_signature_override", None)
    items = [trf("Auto ({0})", [det.label if det is not None else "4/4"])] + [t.label for t in presets]
    selected = 0
    if override is not None:
        for i, t in enumerate(presets):
            if (t.beats_per_bar, t.beat_unit) == (override.beats_per_bar, override.beat_unit):
                selected = i + 1
                break
    dd = Gtk.DropDown.new_from_strings(items)
    dd.set_name("sheet-time-signature")
    dd.set_valign(Gtk.Align.CENTER)
    if override is not None:
        dd.add_css_class("chords-chip-on")
    tip = tr("Time signature: beats per bar for the beat grid, notation and practice (Auto uses the detected one).")
    dd.set_tooltip_text(tip)
    dd.update_property([Gtk.AccessibleProperty.LABEL], [tr("Time signature")])
    dd.set_selected(selected)
    pending = {"source": 0}

    def changed(d, _pspec):
        i = d.get_selected()
        chosen = None if i == 0 or i > len(presets) else presets[i - 1]
        if chosen == getattr(model, "time_signature_override", None):
            return
        if pending["source"]:
            GLib.source_remove(pending["source"])

        def apply():
            pending["source"] = 0
            call(setter, chosen)
            return GLib.SOURCE_REMOVE
        # after the signal: the change rebuilds this bar (and the pill with it)
        pending["source"] = GLib.idle_add(apply)

    dd.connect("notify::selected", changed)
    return dd


TimeSignatureChoice = time_signature_choice


def _on_theme_change(fn) -> None:
    """Redraw after a theme / appearance / skin change (ui/theme.py's listeners)."""
    try:
        from ui import theme
        theme.on_change(fn)
    except Exception:
        pass


def _off_theme_change(fn) -> None:
    try:
        from ui import theme
        theme.off_change(fn)
    except Exception:
        pass


def _markup_color(text: str, color, bold: bool = True, size: str | None = None) -> str:
    attrs = f' foreground="{to_hex(color)}"'
    if bold:
        attrs += ' weight="bold"'
    if size:
        attrs += f' size="{size}"'
    return f"<span{attrs}>{GLib.markup_escape_text(text)}</span>"


# --- widgets -------------------------------------------------------------------------------------

class _SizeBox(Gtk.Box):
    """A vertical box that reports its width changes (Flutter's LayoutBuilder)."""

    def __init__(self, on_resize):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._on_resize = on_resize
        self._last = (0, 0)
        from ui.timeline_view import SizeReportingLayout
        self.set_layout_manager(SizeReportingLayout(self._allocated))

    def _allocated(self, width, height):
        if (width, height) != self._last:
            self._last = (width, height)
            GLib.idle_add(self._on_resize, width, height)


def header(title: str, subtitle: str | None, actions: list, on_back, back_name: str, wrap_below: int = 900,
           width: int = 1000) -> Gtk.Widget:
    """The page's title line (app_look.dart WindowHeader): title, subtitle, actions, ← Back."""
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_SM)
    outer.set_name("page-header")
    for side in ("start", "end"):
        getattr(outer, f"set_margin_{side}")(SPACE_LG)
    outer.set_margin_top(SPACE_MD)
    outer.set_margin_bottom(SPACE_SM)
    top = Gtk.Box(spacing=SPACE_SM)
    texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    texts.set_hexpand(True)
    t = _label(title, "chords-title", "title-2", ellipsize=True)
    t.set_name("page-title")
    texts.append(t)
    if subtitle:
        st = _label(subtitle, "chords-dim", ellipsize=True)
        st.set_name("page-subtitle")
        texts.append(st)
    top.append(texts)
    acts = WrapBox(SPACE_SM, SPACE_SM, align="end")
    for a in actions:
        acts.append(a)
    below = width < wrap_below and actions
    if actions and not below:
        acts.set_valign(Gtk.Align.CENTER)
        top.append(acts)
    back = Gtk.Button()
    inner = Gtk.Box(spacing=4)
    inner.append(Gtk.Image.new_from_icon_name("go-previous-symbolic"))
    inner.append(Gtk.Label(label=tr("Back")))
    back.set_child(inner)
    back.add_css_class("flat")
    back.add_css_class("chords-accent")
    back.set_name(back_name)
    back.set_valign(Gtk.Align.START)
    back.connect("clicked", lambda *_: on_back())
    top.append(back)
    outer.append(top)
    if below:
        acts.set_halign(Gtk.Align.END)
        outer.append(acts)
    return outer


def _ai_icon() -> str:
    """Ask AI's sparkle (``ui.labels.SPARKLE``); the star means favourite in the Library (UX B8)."""
    try:
        from ui.labels import SPARKLE
        return SPARKLE
    except Exception:  # noqa: BLE001
        return "dialog-information-symbolic"


def _icon_widget(name: str, size: int = 16) -> Gtk.Widget:
    """A symbolic icon, or an ``nf:`` glyph through ui.app_look.icon()."""
    if name.startswith("nf:"):
        try:
            from ui.app_look import icon
            return icon(name, size)
        except Exception:  # noqa: BLE001
            name = "dialog-information-symbolic"
    return Gtk.Image.new_from_icon_name(name)


def _button(label: str, icon: str | None = None, *, suggested: bool = False, name: str | None = None,
            on_click=None, tooltip: str | None = None) -> Gtk.Button:
    b = Gtk.Button()
    if icon:
        inner = Gtk.Box(spacing=6)
        inner.append(_icon_widget(icon))
        inner.append(Gtk.Label(label=label))
        b.set_child(inner)
    else:
        b.set_label(label)
    if suggested:
        b.add_css_class("suggested-action")
    if name:
        b.set_name(name)
    if tooltip:
        b.set_tooltip_text(tooltip)
    if on_click:
        b.connect("clicked", lambda *_: on_click())
    return b


def chord_pill(chord, naming, scheme, *, selected: bool = False, on_select=None, size: str | None = None) -> Gtk.Widget:
    """A chord name in the accent; clickable when ``on_select`` (opens the fingering preview)."""
    label = chord_name(chord, naming)
    lab = Gtk.Label()
    lab.set_markup(_markup_color(label, text_accent(scheme), size=size))
    if on_select is None:
        return lab
    b = Gtk.Button()
    b.set_child(lab)
    b.add_css_class("chords-chord")
    if selected:
        b.add_css_class("chords-chip-on")
    else:
        b.add_css_class("flat")
    b.set_tooltip_text(tr("Click a chord for fingering"))
    b.chord = chord
    b.set_name("chord-pill")
    b.connect("clicked", lambda *_: on_select(chord))
    return b


class _BarsRow(Gtk.Overlay):
    """One row of the lead sheet: equal cells with bar lines between them."""

    def __init__(self, cells: list[Gtk.Widget], per_row: int, last_index_in_row: int, scheme: dict):
        super().__init__()
        row = Gtk.Box(homogeneous=True)
        for i in range(per_row):
            if i < len(cells):
                cells[i].set_margin_start(SPACE_SM)
                cells[i].set_margin_end(SPACE_SM)
                cells[i].set_margin_top(SPACE_XS)
                cells[i].set_margin_bottom(SPACE_XS)
                row.append(cells[i])
            else:
                row.append(Gtk.Box())
        self.set_child(row)
        lines = Gtk.DrawingArea()
        lines.set_can_target(False)
        n = len(cells)
        col = scheme["outline_variant"]

        def draw(_a, cr, w, h):
            from ui.chord_diagram import line
            cw = w / per_row
            for i in range(n):
                line(cr, i * cw + 1, 0, i * cw + 1, h, col, 2)
            line(cr, n * cw - 1 if n < per_row else w - 1, 0, n * cw - 1 if n < per_row else w - 1, h, col, 2)
        lines.set_draw_func(draw)
        self.add_overlay(lines)


class SheetText(Gtk.Box):
    """Chords over the lyrics, section by section; lines without words as bars."""

    def __init__(self, song, naming, *, width: float = 800, selected=None, on_select_chord=None, colors=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_SM)
        self.set_name("sheet-text")
        self.song = song
        self.naming = naming
        self.selected = selected
        self.on_select = on_select_chord
        self.scheme = color_scheme(colors)
        self.bar_widgets: list[Gtk.Widget] = []
        if not song.sections:
            self.append(_label(tr("This sheet is empty. Edit it to add chords."), "chords-dim"))
            return
        per_row = bars_per_row(width)
        for s in song.sections:
            if s.name:
                lab = Gtk.Label()
                lab.set_markup(_markup_color(s.name, text_accent(self.scheme)))
                lab.set_xalign(0)
                lab.add_css_class("chords-heading")
                lab.set_margin_top(SPACE_MD)
                self.append(lab)
            for block in sheet_blocks(s):
                if isinstance(block, list):
                    self.append(self._bars(block, per_row))
                else:
                    self.append(self._line(block))

    def _pill(self, chord, size: str | None = None):
        return chord_pill(chord, self.naming, self.scheme, selected=self.selected == chord, on_select=self.on_select,
                          size=size)

    def _bars(self, bars, per_row: int) -> Gtk.Widget:
        """Bars as a lead sheet: four to a row (two when narrow), bar lines between."""
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_XS)
        col.set_name("lead-sheet")
        for r in range(0, len(bars), per_row):
            cells = []
            for i in range(r, min(r + per_row, len(bars))):
                cell = WrapBox(SPACE_SM, 2)
                cell.set_name(f"bar-{len(self.bar_widgets)}")
                for c in bars[i]:
                    cell.append(self._pill(c, size="large"))
                self.bar_widgets.append(cell)
                cells.append(cell)
            col.append(_BarsRow(cells, per_row, min(r + per_row, len(bars)) - 1, self.scheme))
        return col

    def _line(self, ln) -> Gtk.Widget:
        if ln.comment is not None:
            lab = Gtk.Label()
            lab.set_markup(f"<i>{GLib.markup_escape_text(ln.comment)}</i>")
            lab.add_css_class("chords-dim")
            lab.set_xalign(0)
            lab.set_wrap(True)
            return lab
        wrap = WrapBox(0, SPACE_XS)
        for chord, word in line_pieces(ln):
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            col.set_valign(Gtk.Align.END)
            if chord is None:
                top = Gtk.Label(label=" ")
            else:
                top = self._pill(chord)
            top.set_halign(Gtk.Align.START)
            top.set_margin_end(SPACE_XS)
            col.append(top)
            w = Gtk.Label(label=word)
            w.set_xalign(0)
            w.add_css_class("chords-lyric")
            col.append(w)
            wrap.append(col)
        return wrap


class SheetCard(Gtk.Box):
    """A collapsible card of the Sheet page (diagrams, chords, solo)."""

    def __init__(self, name: str, toggle_name: str, icon: str, title: str, badge: str | None, open_: bool, on_toggle,
                 child_factory):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("chords-card")
        self.set_name(name)
        head = Gtk.Button()
        head.add_css_class("flat")
        head.set_name(toggle_name)
        row = Gtk.Box(spacing=SPACE_XS)
        row.append(Gtk.Image.new_from_icon_name("pan-down-symbolic" if open_ else "pan-end-symbolic"))
        img = Gtk.Image.new_from_icon_name(icon)
        if open_:
            img.add_css_class("chords-accent")
        row.append(img)
        t = _label(title, "heading", ellipsize=True)
        t.set_hexpand(True)
        row.append(t)
        if badge:
            row.append(_label(badge, "chords-dim", "caption", ellipsize=True))
        head.set_child(row)
        head.connect("clicked", lambda *_: on_toggle())
        self.append(head)
        self.body = None
        if open_:
            self.append(Gtk.Separator())
            body = child_factory()
            for side in ("top", "bottom", "start", "end"):
                getattr(body, f"set_margin_{side}")(SPACE_MD)
            self.body = body
            self.append(body)


class GuitarHandlingPreview(Gtk.Box):
    """The chord's fingering pinned at the bottom of the Sheet (guitar with Open/Barre voicing,
    piano keys or bass), opened by clicking a chord."""

    STRING_NAMES = ["E", "A", "D", "G", "B", "e"]

    def __init__(self, page: "SheetPage", chord, capo: int, narrow: bool):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.set_name("chord-preview-panel")
        self.page = page
        self.chord = chord
        self.capo = capo
        self.narrow = narrow
        self.prefer_open = True
        self.add_css_class("chords-card")
        self.build()

    def build(self) -> None:
        clear_box(self)
        page, m, chord = self.page, self.page.model, self.chord
        naming, left = page.naming, page.left_handed
        s = color_scheme()
        self.append(Gtk.Separator())
        open_shape = shape_for(chord, prefer_open=True)
        barre_shape = shape_for(chord, prefer_open=False)
        has_alt = open_shape is not None and barre_shape is not None and open_shape != barre_shape
        shape = open_shape if self.prefer_open else (barre_shape or open_shape)
        name = chord_name(chord, naming)
        mode = getattr(m, "chord_diagram_mode", "guitar")
        is_piano, is_bass = mode == "piano", mode == "bass"
        bass_shape = bass_shape_for_chord(chord) if is_bass else None
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_propagate_natural_height(True)
        scroller.set_max_content_height(260)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if self.narrow else Gtk.Orientation.HORIZONTAL,
                       spacing=SPACE_XL if not self.narrow else SPACE_SM)
        for side in ("start", "end"):
            getattr(body, f"set_margin_{side}")(SPACE_LG)
        for side in ("top", "bottom"):
            getattr(body, f"set_margin_{side}")(SPACE_MD)
        if is_piano:
            diagram = PianoChordDiagram(chord, label=name, naming=naming, width=148 if self.narrow else 196, highlight=True)
        elif is_bass:
            from ui.bass_diagram import BassChordDiagram
            diagram = BassChordDiagram(chord, label=name, width=88 if self.narrow else 108, left_handed=left, highlight=True)
        else:
            diagram = ChordDiagram(chord, label=name, width=88 if self.narrow else 108, left_handed=left, highlight=True,
                                   shape_of=lambda _c: shape)
        diagram.set_name("chord-preview-diagram")
        diagram.set_valign(Gtk.Align.CENTER)
        diagram.set_halign(Gtk.Align.CENTER)
        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_SM)
        details.set_name("chord-preview-guide")
        details.set_hexpand(True)
        top = Gtk.Box(spacing=SPACE_SM)
        chips = WrapBox(SPACE_SM, SPACE_XS)
        chips.set_hexpand(True)
        title = Gtk.Label()
        title.set_markup(_markup_color(name, text_accent(s), size="x-large"))
        chips.append(title)
        mode_toggle = segmented([("guitar", tr("Guitar"), None, None), ("piano", tr("Piano"), None, None),
                                 ("bass", tr("Bass"), None, None)], mode,
                                lambda v: call(getattr(m, "set_chord_diagram_mode", None), v), name="preview-mode-toggle")
        chips.append(mode_toggle)

        def badge(text, accent=False):
            lab = _label(text, "chords-chip", "caption")
            if accent:
                lab.add_css_class("chords-chip-on")
            return lab
        if not is_piano and not is_bass and shape is not None:
            chips.append(badge(tr("Barre chord") if shape.barre is not None else tr("Open chord"), shape.barre is None))
            if shape.base_fret > 1:
                chips.append(badge(trf("fret {0}", [shape.base_fret])))
        if is_bass and bass_shape is not None and bass_shape.base_fret > 1:
            chips.append(badge(trf("fret {0}", [bass_shape.base_fret])))
        if not is_piano and not is_bass and self.capo > 0:
            chips.append(badge(trf("Capo {0}", [self.capo])))
        if not is_piano and not is_bass and has_alt:
            chips.append(segmented([(True, tr("Open"), None, None), (False, tr("Barre"), None, None)], self.prefer_open,
                                   self._voicing, name="preview-voicing-toggle"))
        top.append(chips)
        hear = _icon_button("audio-volume-high-symbolic", tr("Hear this chord"), flat=False)
        hear.set_name("chord-preview-hear")
        hear.set_valign(Gtk.Align.START)
        hear.connect("clicked", lambda *_: self._hear_chord(mode, shape))
        top.append(hear)
        if page.on_ask_ai is not None:
            ask = _button(tr("Ask AI"), _ai_icon(), name="chord-preview-ask",
                          on_click=lambda: page.on_ask_ai(category="chords", prompt=trf(
                              "How do I play {0} easily and switch to it smoothly?", [name])))
            ask.add_css_class("flat")
            ask.set_valign(Gtk.Align.START)
            top.append(ask)
        close = _icon_button("window-close-symbolic", tr("Dismiss"))
        close.set_name("chord-preview-close")
        close.set_valign(Gtk.Align.START)
        close.connect("clicked", lambda *_: call(getattr(m, "set_preview_chord", None), None))
        top.append(close)
        details.append(top)
        if is_piano:
            details.append(_label(trf("Notes: {0}", [piano_notes_readout(chord, naming)]), "heading", wrap=True))
            details.append(_label(tr("Root key is marked with a solid dot; play the chord tones together or arpeggiate."),
                                  "chords-dim", "caption", wrap=True))
        elif is_bass and bass_shape is not None:
            cells = WrapBox(SPACE_SM, SPACE_XS)
            for st in ([3, 2, 1, 0] if left else [0, 1, 2, 3]):
                cells.append(self._string_cell(BASS_STRING_NAMES[st], bass_shape.frets[st], bass_shape.fingers[st], s))
            details.append(cells)
            details.append(_label(f"{trf('Notes: {0}', [piano_notes_readout(chord, naming)])} · "
                                  f"{tr('1 Index · 2 Middle · 3 Ring · 4 Pinky')}", "chords-dim", "caption", wrap=True))
        elif shape is None:
            details.append(_label(tr("No diagram for this chord"), "chords-dim"))
        else:
            cells = WrapBox(SPACE_SM, SPACE_XS)
            for st in ([5, 4, 3, 2, 1, 0] if left else [0, 1, 2, 3, 4, 5]):
                cells.append(self._string_cell(self.STRING_NAMES[st], shape.frets[st], shape.fingers[st], s))
            details.append(cells)
            notes = []
            if shape.barre is not None:
                notes.append(trf("Barre fret {0} (finger {1})", [shape.barre.fret, shape.barre.finger]))
            notes.append(tr("1 Index · 2 Middle · 3 Ring · 4 Pinky"))
            details.append(_label(" · ".join(notes), "chords-dim", "caption", wrap=True))
        if self.narrow:
            body.append(details)
            body.append(diagram)
        else:
            body.append(diagram)
            body.append(details)
        scroller.set_child(body)
        self.append(scroller)

    def _hear_chord(self, mode: str, shape) -> None:
        m = self.page.model
        a4 = getattr(m, "tuner_a4_hz", 440) or 440
        freqs = chord_preview_freqs(self.chord, mode=mode, shape=shape, capo=self.capo, a4_hz=a4)
        if not freqs:
            return
        fn = getattr(m, "preview_chord_freqs", None)
        if callable(fn):
            _fire(fn, freqs)
            return
        eng = getattr(m, "engine", None)
        hit = getattr(eng, "rhythm_preview_hit", None) if eng is not None else None
        if callable(hit):
            _fire(hit, kind="strum_d", velocity=0.85, chord_freqs=freqs)

    def _voicing(self, prefer_open: bool) -> None:
        self.prefer_open = prefer_open
        # built on the next idle only while the preview is still in a window (a dialog closed
        # meanwhile is not built again)
        GLib.idle_add(lambda: (self.get_root() is not None and self.build(), False)[1])

    @staticmethod
    def _string_cell(string_name: str, fret: int, finger: int, s: dict) -> Gtk.Widget:
        cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        cell.add_css_class("chords-chip")
        if fret > 0:
            cell.add_css_class("chords-chip-on")
        cell.set_size_request(52, -1)
        cell.append(_label(string_name, "chords-dim", "caption-heading", xalign=.5))
        val = Gtk.Label()
        text = "×" if fret < 0 else ("O" if fret == 0 else f"{fret}")
        color = s["on_surface_variant"] if fret < 0 else (s["on_surface"] if fret == 0 else text_accent(s))
        val.set_markup(_markup_color(text, color))
        cell.append(val)
        if finger > 0:
            f = Gtk.Label()
            f.set_markup(f'<span background="{to_hex(s["primary"])}" foreground="{to_hex(s["on_primary"])}" '
                         f'weight="bold"> {finger} </span>')
            cell.append(f)
        return cell


class SheetPage:
    """The Sheet page: ``SheetPage(model).widget``."""

    def __init__(self, model, *, on_back=None, on_practice=None, on_ask_ai=None):
        self.model = model
        self._on_back = on_back
        self._on_practice = on_practice
        self._on_ask_ai = on_ask_ai
        self.widget = _SizeBox(self._resized)
        self.widget.set_name("sheet-page")
        self.widget.set_vexpand(True)
        self.width = 1000
        self.height = 700
        self._pending = False
        self._signature = None
        self._was_editing = False
        self._editing_id = None
        self._dirty = False
        self._debounce = None
        self._disposed = False
        self._videos_card = None
        self.autoscroll_active = False
        self.autoscroll_speed = "medium"
        self._autoscroll_timer = 0
        self._autoscroll_last_t = 0.0
        self._autoscroll_applying = False
        self._autoscroll_btn = None
        self._autoscroll_syncing = False
        self._autoscroll_song_id = getattr(model, "current_id", None)
        self.editor_buffer = None
        self.preview_box = None
        self.preview_song = None
        self.preview_panel = None
        self.sheet_scroller = None
        self.ai_menu = None
        self.ai_send_notice = None
        self._ai_tips_btn = None
        self._ai_check_btn = None
        self._ai_has_timeline = False
        self._ai_shown_helper = None
        self.sheet_text = None
        self.diagrams: list = []
        listen(model, self._changed)
        self._theme_hook = lambda: self.refresh(force=True)
        _on_theme_change(self._theme_hook)
        if getattr(model, "editing", False):
            self._start_editing()
        self.refresh(force=True)

    # --- hooks for ui-shell ---------------------------------------------------------------------

    @property
    def on_ask_ai(self):
        return self._on_ask_ai or getattr(self.model, "on_ask_ai", None)

    def on_back(self) -> None:
        fn = self._on_back or getattr(self.model, "on_back", None)
        if fn is not None:
            fn()
        elif callable(getattr(self.model, "on_open_page", None)):
            self.model.on_open_page("library")

    def on_practice(self) -> None:
        if self._on_practice is not None:
            self._on_practice()
        elif callable(getattr(self.model, "on_open_page", None)):
            self.model.on_open_page("practice")

    def shown(self) -> None:
        self.refresh(force=True)

    def hidden(self) -> None:
        self.stop_autoscroll()
        self._cancel_debounce()
        self._save_if_dirty()

    def reset_for_close(self) -> None:
        self.stop_autoscroll()
        self._save_if_dirty()
        if self.ai_menu is not None:
            self.ai_menu.popdown()

    on_shown = shown
    on_hidden = hidden

    def on_key(self, keyval, state=0) -> bool:
        from gi.repository import Gdk
        if keyval == Gdk.KEY_Escape:
            if self.autoscroll_active:
                self.stop_autoscroll()
                return True
            if self.ai_menu is not None and self.ai_menu.get_visible():
                self.ai_menu.popdown()
                return True
            if getattr(self.model, "preview_chord", None) is not None and not self.model.editing:
                call(self.model.set_preview_chord, None)
                return True
            if getattr(self.model, "editing", False):
                # the first Esc leaves the text field, the next one closes the editor (keeping
                # what was typed, as the hint under the editor says; Cancel discards it)
                tv = getattr(self, "editor_view", None)
                root = tv.get_root() if tv is not None else None
                if root is not None and tv.has_focus():
                    root.set_focus(None)
                    return True
                self.done()
                return True
        return False

    handle_key = on_key

    def dispose(self) -> None:
        self.stop_autoscroll()
        self._cancel_debounce()
        self._save_if_dirty()
        self._disposed = True
        unlisten(self.model, self._changed)
        _off_theme_change(self._theme_hook)
        self._drop_videos_card()

    # --- hands-free auto-scroll -----------------------------------------------------------------

    def _autoscroll_rate(self) -> float:
        for key, _lbl, px_s in AUTOSCROLL_SPEEDS:
            if key == self.autoscroll_speed:
                return px_s
        return 34.0

    def start_autoscroll(self) -> None:
        if self._disposed or getattr(self.model, "editing", False) or self.sheet_scroller is None:
            return
        self.autoscroll_active = True
        self._autoscroll_song_id = getattr(self.model, "current_id", None)
        self._autoscroll_last_t = time.monotonic()
        if not self._autoscroll_timer:
            self._autoscroll_timer = GLib.timeout_add(33, self._autoscroll_tick)
        self._sync_autoscroll_btn()

    def stop_autoscroll(self) -> None:
        if self._autoscroll_timer:
            try:
                GLib.source_remove(self._autoscroll_timer)
            except Exception:  # noqa: BLE001
                pass
            self._autoscroll_timer = 0
        was = self.autoscroll_active
        self.autoscroll_active = False
        if was:
            self._sync_autoscroll_btn()

    def set_autoscroll_speed(self, speed: str) -> None:
        if any(k == speed for k, _l, _r in AUTOSCROLL_SPEEDS):
            self.autoscroll_speed = speed

    def _sync_autoscroll_btn(self) -> None:
        btn = self._autoscroll_btn
        if btn is None:
            return
        self._autoscroll_syncing = True
        try:
            if btn.get_active() != self.autoscroll_active:
                btn.set_active(self.autoscroll_active)
        finally:
            self._autoscroll_syncing = False

    def _on_autoscroll_toggled(self, active: bool) -> None:
        if self._autoscroll_syncing:
            return
        if active:
            self.start_autoscroll()
        else:
            self.stop_autoscroll()

    def _autoscroll_tick(self) -> bool:
        if self._disposed or not self.autoscroll_active or self.sheet_scroller is None or getattr(self.model, "editing", False):
            self._autoscroll_timer = 0
            self.autoscroll_active = False
            self._sync_autoscroll_btn()
            return False
        now = time.monotonic()
        dt = max(0.005, min(0.25, now - self._autoscroll_last_t))
        self._autoscroll_last_t = now
        adj = self.sheet_scroller.get_vadjustment()
        max_val = max(0.0, adj.get_upper() - adj.get_page_size())
        cur = adj.get_value()
        if max_val <= 0.0 or cur >= max_val - 0.5:
            self._autoscroll_timer = 0
            self.autoscroll_active = False
            self._sync_autoscroll_btn()
            return False
        nxt = min(max_val, cur + self._autoscroll_rate() * dt)
        self._autoscroll_applying = True
        try:
            adj.set_value(nxt)
        finally:
            self._autoscroll_applying = False
        if nxt >= max_val - 0.5:
            self._autoscroll_timer = 0
            self.autoscroll_active = False
            self._sync_autoscroll_btn()
            return False
        return True

    def _on_vadj_changed(self, _adj) -> None:
        if self.autoscroll_active and not self._autoscroll_applying:
            self.stop_autoscroll()

    def _on_manual_scroll(self, *_args) -> bool:
        if self.autoscroll_active:
            self.stop_autoscroll()
        return False

    def _drop_videos_card(self) -> None:
        """The suggested-videos card listens to the model: it is ended explicitly (GTK 4 never
        destroys a widget the model still holds through its listener)."""
        card, self._videos_card = self._videos_card, None
        if card is not None:
            call(getattr(card, "dispose", None))

    # --- settings -------------------------------------------------------------------------------

    @property
    def settings(self) -> dict:
        s = getattr(self.model, "settings", None)
        if isinstance(s, dict):
            return s
        try:
            return self.model.services.settings.read()
        except Exception:
            return {}

    @property
    def naming(self):
        return naming_of(self.settings.get("note_names"))

    @property
    def left_handed(self) -> bool:
        return self.settings.get("left_handed") is True

    # --- the editor's draft ---------------------------------------------------------------------

    def _changed(self) -> None:
        if self._disposed:
            return
        m = self.model
        if m.current_id != self._autoscroll_song_id:
            self.stop_autoscroll()
            self._autoscroll_song_id = m.current_id
        # another song was opened while editing: the draft goes to its own song first
        if self._was_editing and m.current_id != self._editing_id:
            self._save_if_dirty()
            self._was_editing = False
        if m.editing and not self._was_editing:
            self.stop_autoscroll()
            self._start_editing()
        # the editor closed (Back, Esc): what was typed is kept
        if not m.editing and self._was_editing:
            self._cancel_debounce()
            self._save_if_dirty()
            self._was_editing = False
            self.preview_box = None
        self._schedule()

    def _start_editing(self) -> None:
        from chords.formats import ChordPro
        m = self.model
        self._was_editing = True
        self._editing_id = m.current_id
        b = m.base
        text = "" if b is None else ChordPro.write(b.copy_with(timeline=()))
        self.editor_buffer = Gtk.TextBuffer()
        self.editor_buffer.set_text(text)
        self.editor_buffer.connect("changed", self._edited)
        self.preview_song = b
        self._dirty = False

    def _save_if_dirty(self) -> None:
        if not self._dirty or self.editor_buffer is None:
            return
        self._dirty = False
        b = self.editor_buffer
        text = b.get_text(b.get_start_iter(), b.get_end_iter(), True)
        call(getattr(self.model, "save_text", None), text, id=self._editing_id)

    def _edited(self, buf) -> None:
        self._dirty = True
        self._cancel_debounce()
        self._debounce = GLib.timeout_add(250, self._reparse)

    def _cancel_debounce(self) -> None:
        if self._debounce is not None:
            try:
                GLib.source_remove(self._debounce)
            except Exception:  # noqa: BLE001
                pass
            self._debounce = None

    def _reparse(self) -> bool:
        self._debounce = None
        from chords.formats import ChordPro
        b = self.editor_buffer
        # the editor closed meanwhile (Done within the quarter second): nothing to preview
        if b is None or self._disposed or not getattr(self.model, "editing", False) or self.preview_box is None:
            return False
        try:
            self.preview_song = ChordPro.parse(b.get_text(b.get_start_iter(), b.get_end_iter(), True))
        except Exception:
            return False
        self._fill_preview()
        return False

    def done(self) -> None:
        """Edit → Done: the text is saved and the editor closes."""
        self._cancel_debounce()
        self._save_if_dirty()
        call(getattr(self.model, "set_editing", None), False)

    def cancel_edit(self) -> None:
        """Edit → Cancel: what was typed since the editor opened is dropped, the editor closes."""
        self._cancel_debounce()
        self._dirty = False
        call(getattr(self.model, "set_editing", None), False)

    # --- building -------------------------------------------------------------------------------

    def _resized(self, width, height) -> bool:
        if self._disposed:
            return False
        old = (self.width, self.height)
        self.width, self.height = width, height
        if (bars_per_row(old[0] - 2 * SPACE_LG) != bars_per_row(width - 2 * SPACE_LG)
                or abs(diagram_width(old[0]) - diagram_width(width)) >= 4
                or (old[0] < 760) != (width < 760) or (old[0] < 900) != (width < 900)
                or (old[0] < 520) != (width < 520)):
            self.refresh(force=True)
        return False

    def _schedule(self) -> None:
        if self._pending:
            return
        self._pending = True

        def run():
            self._pending = False
            if not self._disposed:
                self.refresh()
            return False
        GLib.idle_add(run)

    def _state_signature(self):
        m = self.model
        st = self.settings
        tips = getattr(m, "tips", None)
        corr = getattr(m, "corrections", None)
        return (id(m.base), m.current_id, repr(getattr(m, "options", None)), m.editing,
                repr(getattr(m, "preview_chord", None)),
                getattr(m, "chord_diagram_mode", None), id(tips), id(corr), getattr(m, "asking_ai", False),
                getattr(m, "show_sheet_diagrams", True), getattr(m, "show_sheet_chords", True),
                getattr(m, "show_sheet_solo", True), getattr(m, "main_chords_only", None),
                getattr(m, "tempo_factor", 1.0), str(getattr(m, "effective_time_signature", "")),
                str(getattr(m, "time_signature_override", None)), st.get("note_names"), st.get("left_handed"),
                getattr(m, "ai_enabled", None),     # the effective switch (helpers found), not the raw setting
                getattr(m, "searching_videos", False), len(getattr(m, "suggested_videos", None) or ()),
                getattr(m, "video_search_error", None), getattr(m, "suggested_videos_for_id", None),
                getattr(m, "has_detection", False), id(getattr(m, "analysis", None)))

    def refresh(self, force: bool = False) -> None:
        if self._disposed:
            return
        self._fill_ai_send_notice()
        sig = self._state_signature()
        if not force and sig == self._signature:
            return
        self._signature = sig
        m = self.model
        scroll = self.sheet_scroller.get_vadjustment().get_value() if self.sheet_scroller is not None else 0
        self._drop_videos_card()
        if not m.editing:
            self.preview_box = None
        clear_box(self.widget)
        self.sheet_scroller = None
        self.preview_panel = None
        self.ai_menu = None
        self.ai_send_notice = None
        self._ai_tips_btn = None
        self._ai_check_btn = None
        self._ai_has_timeline = False
        self._ai_shown_helper = None
        self.diagrams = []
        b, sheet = m.base, m.sheet
        if b is None or sheet is None:
            return
        self.widget.append(self._header(b, sheet))
        self.widget.append(self._toolbar(sheet))
        self.widget.append(Gtk.Separator())
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.set_vexpand(True)
        if m.editing:
            content.append(self._editor_view())
        else:
            content.append(self._sheet_view(sheet.played))
        self.widget.append(content)
        if not m.editing and getattr(m, "preview_chord", None) is not None:
            self.preview_panel = GuitarHandlingPreview(self, m.preview_chord, sheet.capo, self.width < 520)
            self.widget.append(self.preview_panel)
        if self.sheet_scroller is not None and scroll:
            adj = self.sheet_scroller.get_vadjustment()
            def _restore():
                if not self._disposed:
                    self._autoscroll_applying = True
                    try:
                        adj.set_value(scroll)
                    finally:
                        self._autoscroll_applying = False
                return False
            GLib.idle_add(_restore)

    def _header(self, b, sheet) -> Gtk.Widget:
        m = self.model
        e = getattr(m, "current", None)
        facts = []
        if b.artist:
            facts.append(b.artist)
        if sheet.sounding_key is not None:
            facts.append(trf("Key {0}", [key_name(sheet.sounding_key, self.naming)]))
        if sheet.capo > 0:
            facts.append(trf("Capo {0}", [sheet.capo]))
        tempo = getattr(m, "shown_tempo", None)
        if tempo is not None:
            facts.append(trf("{0} BPM", [round(tempo)]))
        edit = _button(tr("Done") if m.editing else tr("Edit"), "object-select-symbolic" if m.editing else "document-edit-symbolic",
                       name="sheet-edit", on_click=lambda: self.done() if m.editing else call(m.set_editing, True),
                       tooltip=tr("Save and close the editor (Esc)") if m.editing else None)
        export = _button(tr("Export PDF"), "x-office-document-symbolic", name="sheet-export", on_click=self.export)
        practice = _button(tr("Practice"), "media-playback-start-symbolic", suggested=True, name="sheet-practice",
                           on_click=self.on_practice)
        title = b.title or (e.title if e is not None else "") or tr("Untitled")
        actions = [edit, self._ai_menu(b), export]
        notes = self._notes_menu()
        if notes is not None:
            actions.append(notes)
        actions.append(practice)
        if m.editing:
            cancel = _button(tr("Cancel"), name="sheet-edit-cancel", on_click=self.cancel_edit,
                             tooltip=tr("Close the editor without the changes"))
            cancel.add_css_class("flat")
            actions.insert(0, cancel)
        return header(title, " · ".join(facts) or None, actions, self.on_back,
                      "sheet-back", wrap_below=900, width=self.width)

    def _fill_ai_send_notice(self) -> None:
        """Keep the Sheet's Ask AI popover notice, pinned helper id and direct-send buttons'
        sensitivity in sync with the model — called on popover show and at the top of refresh()
        before the signature early-return (e.g. when a background refresh_ai_helpers() finishes
        while the popover stays open)."""
        notice = self.ai_send_notice
        if notice is None:
            return
        from ui.labels import SHEET_AI_SENDS, send_notice, tr as _tr
        m = self.model
        helper = getattr(m, "ai_helper_in_use", None)
        missing = getattr(m, "ai_helper_unavailable", None)
        text = send_notice(helper, missing)
        if text and not missing:        # 1.4.14: which song details the two direct sends carry
            text = f"{text} {_tr(SHEET_AI_SENDS)}"
        notice.set_label(text)
        notice.set_visible(bool(text))
        # Pin the exact helper id actually rendered in the notice (None when empty or "not available")
        # so the two direct sends never go to a helper whose destination/warning was not rendered.
        self._ai_shown_helper = helper.get("id") if (not missing and isinstance(helper, dict) and text) else None
        probing = bool(getattr(m, "ai_helpers_loading", False)) and helper is None
        if self._ai_tips_btn is not None:
            self._ai_tips_btn.set_sensitive(not probing)
        if self._ai_check_btn is not None:
            self._ai_check_btn.set_sensitive(self._ai_has_timeline and not probing)

    def _ai_menu(self, b) -> Gtk.Widget:
        m = self.model
        mb = Gtk.MenuButton()
        mb.set_name("sheet-ai")
        inner = Gtk.Box(spacing=6)
        if getattr(m, "asking_ai", False):
            sp = Gtk.Spinner()
            sp.start()
            inner.append(sp)
        else:
            inner.append(_icon_widget(_ai_icon()))
        inner.append(Gtk.Label(label=tr("Ask AI")))
        mb.set_child(inner)
        if getattr(m, "ai_enabled", True) is False:
            # the entries still work: the model says how to turn Ask AI on
            mb.set_tooltip_text(tr("Ask AI is off. Turn it on in Settings › AI."))
        if getattr(m, "asking_ai", False):
            mb.set_sensitive(False)
        pop = Gtk.Popover()
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        # Where the two direct sends below go, with the forwarding warning: always shown above them
        # (1.4.10), filled again on every refresh() and each time the menu opens.
        notice = Gtk.Label(xalign=0, wrap=True, max_width_chars=44)
        notice.set_name("sheet-ai-send-notice")
        notice.add_css_class("dim-label")
        col.append(notice)
        self.ai_send_notice = notice

        def item(name, icon, text, fn, sensitive=True):
            btn = _button(text, icon, name=name)
            btn.add_css_class("flat")
            btn.set_sensitive(sensitive)

            def go(*_):
                pop.popdown()
                fn()
            btn.connect("clicked", go)
            col.append(btn)
            return btn
        self._ai_has_timeline = bool(b.timeline)
        self._ai_tips_btn = item("ai-tips", "dialog-information-symbolic", tr("Beginner tips and strumming"),
                                 lambda: call(getattr(m, "ask_tips", None), shown_helper=self._ai_shown_helper))
        self._ai_check_btn = item("ai-check", "object-select-symbolic", tr("Check the detected chords"),
                                  lambda: call(getattr(m, "ask_check", None), shown_helper=self._ai_shown_helper),
                                  sensitive=self._ai_has_timeline)
        if self.on_ask_ai is not None:
            item("ai-coach", _ai_icon(), tr("Open Ask AI…"), lambda: self.on_ask_ai(category="chords"))
        self._fill_ai_send_notice()
        pop.connect("show", lambda *_: self._fill_ai_send_notice())
        pop.set_child(col)
        mb.set_popover(pop)
        self.ai_menu = pop
        return mb

    def _stepper(self, key: str, label: str, value: int, down, up, tip: str) -> Gtk.Widget:
        box = Gtk.Box()
        box.add_css_class("linked")
        box.add_css_class("chords-stepper")
        box.set_tooltip_text(tip)
        minus = _icon_button("list-remove-symbolic", trf("{0} down", [label]), flat=False)
        minus.set_name(f"{key}-down")
        minus.set_sensitive(down is not None)
        if down:
            minus.connect("clicked", lambda *_: down())
        plus = _icon_button("list-add-symbolic", trf("{0} up", [label]), flat=False)
        plus.set_name(f"{key}-up")
        plus.set_sensitive(up is not None)
        if up:
            plus.connect("clicked", lambda *_: up())
        sign = "+" if value > 0 and key == "transpose" else ""
        val = Gtk.Button(label=f"{label} {sign}{value}")
        val.set_name(f"{key}-value")
        val.set_can_target(False)
        box.append(minus)
        box.append(val)
        box.append(plus)
        return box

    def _toolbar(self, sheet) -> Gtk.Widget:
        m = self.model
        o = m.options
        bar = WrapBox(SPACE_SM, SPACE_SM)
        for side in ("start", "end"):
            getattr(bar, f"set_margin_{side}")(SPACE_LG)
        for side in ("top", "bottom"):
            getattr(bar, f"set_margin_{side}")(SPACE_SM)

        def chip(name, icon, text, active, on, tip):
            t = Gtk.ToggleButton()
            inner = Gtk.Box(spacing=6)
            inner.append(Gtk.Image.new_from_icon_name(icon))
            inner.append(Gtk.Label(label=text))
            t.set_child(inner)
            t.set_active(bool(active))
            t.set_name(name)
            t.set_tooltip_text(tip)
            t.connect("toggled", lambda btn: on(btn.get_active()))
            return t
        # Easy off: back to the capo there was before (kept while Easy was on)
        bar.append(chip("sheet-easy", "face-smile-symbolic", tr("Easy"), o.easy, lambda v: call(m.set_options, o.copy_with(easy=v)),
                        tr("Picks the capo so that only easy open chords are left; the song sounds the same.")))
        capo = sheet.capo
        bar.append(self._stepper(
            "capo", tr("Capo"), capo,
            (lambda: call(m.set_options, o.copy_with(easy=False, capo=capo - 1))) if capo > 0 else None,
            (lambda: call(m.set_options, o.copy_with(easy=False, capo=capo + 1))) if capo < 9 else None,
            tr("Capo on a fret: the shapes go down, the song sounds the same.")))
        tp = o.transpose
        bar.append(self._stepper(
            "transpose", tr("Transpose"), tp,
            (lambda: call(m.set_options, o.copy_with(transpose=tp - 1))) if tp > -11 else None,
            (lambda: call(m.set_options, o.copy_with(transpose=tp + 1))) if tp < 11 else None,
            tr("Moves the whole song up or down: it sounds higher or lower.")))
        bar.append(chip("sheet-reduce", "view-restore-symbolic", tr("Reduce chords"), o.reduce,
                        lambda v: call(m.set_options, o.copy_with(reduce=v)),
                        tr("Plays Cmaj7 as C, Gsus4 as G, Em7 as Em, and drops the bass of slash chords.")))
        if getattr(m, "has_detection", False):
            bar.append(chip("sheet-main-chords", "view-list-symbolic", tr("Main chords only"), m.main_chords_only,
                            lambda v: call(m.set_main_chords_only, v),
                            tr("Leaves out chords the detection heard only briefly; they are folded into the song’s main chords.")))
        if getattr(getattr(m, "base", None), "tempo", None) is not None:
            bar.append(tempo_choice(m))
        meter = time_signature_choice(m)
        if meter is not None:
            bar.append(meter)
        self._autoscroll_btn = None
        if not m.editing:
            as_box = Gtk.Box(spacing=4)
            as_box.set_valign(Gtk.Align.CENTER)
            as_btn = chip("sheet-autoscroll", "go-down-symbolic", tr("Auto-scroll"), self.autoscroll_active,
                          self._on_autoscroll_toggled,
                          tr("Hands-free scroll down the sheet (stops on manual scroll or Esc)"))
            self._autoscroll_btn = as_btn
            as_box.append(as_btn)
            speed_keys = [k for k, _l, _r in AUTOSCROLL_SPEEDS]
            speed_dd = Gtk.DropDown.new_from_strings([tr(l) for _k, l, _r in AUTOSCROLL_SPEEDS])
            speed_dd.set_name("sheet-autoscroll-speed")
            speed_dd.set_valign(Gtk.Align.CENTER)
            speed_dd.set_tooltip_text(tr("Auto-scroll speed"))
            speed_dd.update_property([Gtk.AccessibleProperty.LABEL], [tr("Auto-scroll speed")])
            try:
                speed_dd.set_selected(speed_keys.index(self.autoscroll_speed))
            except ValueError:
                speed_dd.set_selected(1)
            speed_dd.connect("notify::selected", lambda d, _p: self.set_autoscroll_speed(
                speed_keys[d.get_selected()] if 0 <= d.get_selected() < len(speed_keys) else "medium"))
            as_box.append(speed_dd)
            bar.append(as_box)
        if sheet.capo > 0 and sheet.sounding_key is not None:
            note = _label(trf("Capo {0}: you play these shapes, it sounds in {1}.",
                              [sheet.capo, key_name(sheet.sounding_key, self.naming)]), "chords-dim", "caption", wrap=True)
            note.set_valign(Gtk.Align.CENTER)
            bar.append(note)
        return bar

    def _toggle_preview(self, chord) -> None:
        m = self.model
        call(getattr(m, "set_preview_chord", None), None if m.preview_chord == chord else chord)

    def _diagram_row(self, played, interactive: bool) -> Gtk.Widget | None:
        chords = list(played.distinct_chords)
        if not chords:
            return None
        m = self.model
        mode = getattr(m, "chord_diagram_mode", "guitar")
        width = diagram_width(self.width - (self.width / 2 if m.editing and self.width >= 760 else 0))
        piano_w = max(124.0, width * 1.38)
        row = Gtk.Box(spacing=SPACE_MD)
        for c in chords:
            selected = interactive and m.preview_chord == c
            d = diagram_for(m, c, width=piano_w if mode == "piano" else width, naming=self.naming,
                            left_handed=self.left_handed, highlight=selected)
            d.set_name(f"diagram-{c}")
            d.set_valign(Gtk.Align.START)
            self.diagrams.append(d)
            if interactive:
                b = Gtk.Button()
                b.set_child(d)
                b.add_css_class("flat")
                if selected:
                    b.add_css_class("chords-chip-on")
                b.set_tooltip_text(chord_name(c, self.naming))
                b.connect("clicked", lambda *_a, ch=c: self._toggle_preview(ch))
                row.append(b)
            else:
                row.append(d)
        if not interactive:
            # the editor's half-width preview wraps the diagrams (no hidden last one behind a scroller)
            wrap = WrapBox(SPACE_MD, SPACE_MD)
            wrap.set_name("diagram-row")
            child = row.get_first_child()
            while child is not None:
                nxt = child.get_next_sibling()
                row.remove(child)
                wrap.append(child)
                child = nxt
            return wrap
        sw = Gtk.ScrolledWindow()
        sw.set_name("diagram-row")
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        sw.set_propagate_natural_height(True)
        sw.set_child(row)
        return sw

    def _sheet_view(self, played) -> Gtk.Widget:
        m = self.model
        sw = Gtk.ScrolledWindow()
        sw.set_name("sheet-scroll")
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_vexpand(True)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_MD)
        for side in ("top", "bottom", "start", "end"):
            getattr(col, f"set_margin_{side}")(SPACE_LG)
        distinct = list(played.distinct_chords)
        mode = getattr(m, "chord_diagram_mode", "guitar")
        if distinct:
            def diagrams_body():
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_SM)
                toggle = segmented([("guitar", tr("Guitar"), "view-grid-symbolic", None),
                                    ("piano", tr("Piano"), "input-keyboard-symbolic", None),
                                    ("bass", tr("Bass"), "audio-x-generic-symbolic", None)], mode,
                                   lambda v: call(getattr(m, "set_chord_diagram_mode", None), v), name="sheet-chord-mode")
                toggle.set_halign(Gtk.Align.START)
                box.append(toggle)
                row = self._diagram_row(played, interactive=True)
                if row is not None:
                    box.append(row)
                return box
            col.append(SheetCard("sheet-diagrams-card", "toggle-sheet-diagrams",
                                 {"piano": "input-keyboard-symbolic", "bass": "audio-x-generic-symbolic"}.get(
                                     mode, "view-grid-symbolic"),
                                 tr("Chord diagrams"), f"{len(distinct)}", getattr(m, "show_sheet_diagrams", True),
                                 lambda: call(getattr(m, "toggle_sheet_section", None), "diagrams"), diagrams_body))
        for card in self._ai_cards():
            col.append(card)

        def chords_body():
            self.sheet_text = SheetText(played, self.naming, width=self.width - 4 * SPACE_LG,
                                        selected=getattr(m, "preview_chord", None), on_select_chord=self._toggle_preview)
            return self.sheet_text
        self.sheet_text = None
        col.append(SheetCard("sheet-chords-card", "toggle-sheet-chords", "emblem-music-symbolic", tr("Chords"),
                             tr("Click a chord for fingering"), getattr(m, "show_sheet_chords", True),
                             lambda: call(getattr(m, "toggle_sheet_section", None), "chords"), chords_body))
        videos = self._suggested_videos()
        if videos is not None:
            col.append(videos)
        solo = self._solo_tabs()
        if solo is not None:
            col.append(solo)
        sw.set_child(col)
        sw.get_vadjustment().connect("value-changed", self._on_vadj_changed)
        scroll_ctrl = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        scroll_ctrl.connect("scroll", self._on_manual_scroll)
        sw.add_controller(scroll_ctrl)
        self.sheet_scroller = sw
        return sw

    def _suggested_videos(self):
        m = self.model
        e = getattr(m, "current", None)
        if e is None:
            return None
        kind = _kind_name(getattr(getattr(e, "source", None), "kind", ""))
        show = (kind == "ai" and not getattr(e, "has_audio", False)) or (
            getattr(m, "suggested_videos_for_id", None) == m.current_id and (
                getattr(m, "searching_videos", False) or getattr(m, "suggested_videos", None)
                or getattr(m, "video_search_error", None) is not None))
        if not show:
            return None
        try:
            from ui.suggested_videos import SuggestedVideosCard
        except Exception:
            return None
        query = " ".join(x for x in (e.title, e.artist) if x and x.strip())
        try:
            card = SuggestedVideosCard(m, query_fallback=query, for_song_id=m.current_id)
        except TypeError:
            card = SuggestedVideosCard(m)
        self._videos_card = card
        return card if isinstance(card, Gtk.Widget) else card.widget

    def _solo_tabs(self):
        """The detected solos as guitar tab under the chords, played as the sheet is."""
        m = self.model
        if not hasattr(m, "solo_tabs_for"):
            return None
        chars = int(max(24, min(160, math.floor((self.width - 4 * SPACE_LG) / (13 * .62)))))
        try:
            tabs = list(m.solo_tabs_for(width=chars))
        except Exception:
            return None
        if not tabs:
            return None

        def body():
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_XS)
            box.set_name("solo-tabs")
            s = color_scheme()
            for i, t in enumerate(tabs):
                head = tr("Solo") if len(tabs) == 1 else trf("Solo {0}", [i + 1])
                lab = Gtk.Label()
                lab.set_markup(_markup_color(f"{head} · {duration_label(t.start)}–{duration_label(t.end)}", text_accent(s)))
                lab.set_xalign(0)
                if i:
                    lab.set_margin_top(SPACE_MD)
                box.append(lab)
                sw = Gtk.ScrolledWindow()
                sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
                sw.set_propagate_natural_height(True)
                tab = Gtk.Label(label="\n".join(t.lines))
                tab.set_selectable(True)
                tab.set_xalign(0)
                tab.add_css_class("monospace")
                tab.add_css_class("chords-mono")
                tab.set_name(f"solo-tab-{i}")
                sw.set_child(tab)
                box.append(sw)
            return box
        return SheetCard("sheet-solo-card", "toggle-sheet-solo", "media-eq-symbolic", tr("Solo"), f"{len(tabs)}",
                         getattr(m, "show_sheet_solo", True),
                         lambda: call(getattr(m, "toggle_sheet_section", None), "solo"), body)

    def _ai_cards(self) -> list:
        m = self.model
        out = []
        t = getattr(m, "tips", None)
        if t is not None and (getattr(t, "transitions", None) or getattr(t, "note", "")):
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_XS)
            card.add_css_class("chords-card")
            card.set_name("tips-card")
            for side in ("top", "bottom", "start", "end"):
                getattr(card, f"set_margin_{side}")(0)
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_XS)
            for side in ("top", "bottom", "start", "end"):
                getattr(inner, f"set_margin_{side}")(SPACE_MD)
            inner.append(_label(tr("Tips"), "heading"))
            inner.append(_label(trf("Strumming: {0}", [t.strumming]), "chords-mono", "monospace", wrap=True))
            if t.note:
                inner.append(_label(t.note, wrap=True))
            for tr_ in t.transitions:
                frm = getattr(tr_, "from_", None) or getattr(tr_, "from_chord", None) or getattr(tr_, "frm", None)
                to = getattr(tr_, "to", None)
                text = f"• {chord_name(frm, self.naming) if frm is not None else ''} → " \
                       f"{chord_name(to, self.naming) if to is not None else ''}: {tr_.tip}"
                inner.append(_label(text, "caption", wrap=True))
            card.append(inner)
            out.append(card)
        corr = getattr(getattr(m, "corrections", None), "corrections", None)
        if corr:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            card.add_css_class("chords-card")
            card.set_name("corrections-card")
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_XS)
            for side in ("top", "bottom", "start", "end"):
                getattr(inner, f"set_margin_{side}")(SPACE_MD)
            inner.append(_label(trf("The AI suggests {0} corrections", [len(corr)]), "heading"))
            for x in list(corr)[:12]:
                reason = f"  · {x.reason}" if x.reason else ""
                inner.append(_label(f"{duration_label(x.start)}  →  {chord_name(x.chord, self.naming)}{reason}", "caption",
                                    wrap=True))
            if len(corr) > 12:
                inner.append(_label(trf("and {0} more", [len(corr) - 12]), "caption"))
            row = Gtk.Box(spacing=SPACE_SM)
            row.set_halign(Gtk.Align.END)
            dismiss = _button(tr("Dismiss"), name="corrections-dismiss",
                              on_click=lambda: call(getattr(m, "dismiss_corrections", None)))
            dismiss.add_css_class("flat")
            row.append(dismiss)
            row.append(_button(tr("Apply"), suggested=True, name="corrections-apply",
                               on_click=lambda: call(getattr(m, "apply_corrections", None))))
            inner.append(row)
            card.append(inner)
            out.append(card)
        return out

    def _editor_view(self) -> Gtk.Widget:
        if self.editor_buffer is None:
            self._start_editing()
        narrow = self.width < 760
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if narrow else Gtk.Orientation.HORIZONTAL, homogeneous=True)
        box.set_vexpand(True)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_XS)
        for side in ("top", "bottom", "start", "end"):
            getattr(left, f"set_margin_{side}")(SPACE_LG)
        sw = Gtk.ScrolledWindow()
        sw.set_vexpand(True)
        tv = Gtk.TextView(buffer=self.editor_buffer)
        from ui.app_look import guard_text_field
        from ui.home import MAX_FOREIGN_BYTES
        guard_text_field(tv, paste_limit=MAX_FOREIGN_BYTES)
        tv.set_name("chordpro-editor")
        tv.set_monospace(True)
        tv.set_wrap_mode(Gtk.WrapMode.NONE)
        tv.set_top_margin(SPACE_SM)
        tv.set_left_margin(SPACE_SM)
        sw.set_child(tv)
        left.append(sw)
        left.append(_label(tr("ChordPro: {title: …}, [G]chords in the words, {start_of_chorus} … {end_of_chorus}"),
                           "chords-dim", "caption", wrap=True))
        left.append(_label(tr("Done or Esc saves and closes; Cancel drops the changes. Ctrl+Z undoes typing."),
                           "chords-dim", "caption", wrap=True))
        self.editor_view = tv
        box.append(left)
        preview = Gtk.ScrolledWindow()
        preview.set_name("chordpro-preview")
        preview.set_vexpand(True)
        preview.set_hexpand(True)
        self.preview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_LG)
        for side in ("top", "bottom", "start", "end"):
            getattr(self.preview_box, f"set_margin_{side}")(SPACE_LG)
        preview.set_child(self.preview_box)
        box.append(preview)
        self._fill_preview()
        GLib.idle_add(lambda: (not self._disposed and tv.get_root() is not None and tv.grab_focus(), False)[1])
        return box

    def _fill_preview(self) -> None:
        box = getattr(self, "preview_box", None)
        if box is None:
            return
        from ui.model import compute_sheet
        m = self.model
        song = self.preview_song or m.base
        if song is None:
            return
        try:
            played = compute_sheet(song, m.options).played
        except Exception:
            played = song
        clear_box(box)
        self.diagrams = []
        row = self._diagram_row(played, interactive=False)
        if row is not None:
            box.append(row)
        box.append(SheetText(played, self.naming, width=(self.width / 2 if self.width >= 760 else self.width) - 2 * SPACE_LG))

    # --- export ---------------------------------------------------------------------------------

    def export(self):
        """Export PDF: written off the GTK loop; a Task resolving to the path (or None)."""
        from ui.pdf_export import export_sheet
        return export_sheet(self.model, self.settings)

    def _notes_menu(self) -> Gtk.Widget | None:
        """Export notes PDF…: a pop-over with the instruments that have notes (and the lead
        line); none when the song has no detected notes."""
        try:
            from ui.notes_pdf import notes_instruments
            insts = notes_instruments(self.model)
        except Exception:  # noqa: BLE001 - the sheet still shows
            insts = []
        if not insts or getattr(self.model, "editing", False):
            return None
        mb = Gtk.MenuButton()
        mb.set_name("sheet-export-notes")
        inner = Gtk.Box(spacing=6)
        inner.append(Gtk.Image.new_from_icon_name("audio-x-generic-symbolic"))
        inner.append(Gtk.Label(label=tr("Export notes PDF…")))
        mb.set_child(inner)
        mb.set_tooltip_text(tr("The notes of one instrument as sheet music (and tab), quantised to the beat"))
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(SPACE_XS)
        box.append(_label(tr("Notes of"), "chords-dim", "caption"))
        for inst, name in insts:
            b = Gtk.Button(label=name)
            b.set_name(f"sheet-export-notes-{inst}")
            b.add_css_class("flat")
            b.get_child().set_xalign(0)
            b.connect("clicked", lambda _b, i=inst: (pop.popdown(), self.export_notes(i)))
            box.append(b)
        pop.set_child(box)
        mb.set_popover(pop)
        return mb

    def export_notes(self, instrument: str):
        """Export notes PDF: written off the GTK loop; a Task resolving to the path (or None)."""
        from ui.notes_pdf import export_notes_pdf
        return export_notes_pdf(self.model, instrument, self.settings)
