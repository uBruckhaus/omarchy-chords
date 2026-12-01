"""Help: animated, theme-aware feature previews (drawn with cairo) and the keyboard shortcuts. Respects
the desktop's reduced motion (frozen at an expressive frame) and can pause or resume the animations.
Port of help_page.dart; all words through chords.i18n (8 languages)."""
from __future__ import annotations

import math

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import GLib, Gtk, Pango, PangoCairo  # noqa: E402

from ui import theme  # noqa: E402
from ui.app_look import AppSpace, button, icon, label, scrolled, section_card, window_header  # noqa: E402
from ui.core_bridge import tr  # noqa: E402

CYCLE_US = 8_000_000   # one loop of the previews: 8 s


def _c(cr, hex_, alpha=1.0):
    cr.set_source_rgba(*theme.rgba(hex_), alpha)


def _rrect(cr, x, y, w, h, r):
    r = max(0.0, min(r, w / 2, h / 2))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _text(cr, text, cx, cy, color, size=11, bold=True):
    layout = PangoCairo.create_layout(cr)
    desc = Pango.FontDescription.from_string(f"Sans {'Bold' if bold else ''} {size}px".replace("  ", " "))
    desc.set_absolute_size(size * Pango.SCALE)
    if bold:
        desc.set_weight(Pango.Weight.BOLD)
    layout.set_font_description(desc)
    layout.set_text(text, -1)
    w, h = layout.get_pixel_size()
    _c(cr, color)
    cr.move_to(cx - w / 2, cy - h / 2)
    PangoCairo.show_layout(cr, layout)


def _line(cr, x1, y1, x2, y2, color, width=1.0, alpha=1.0):
    _c(cr, color, alpha)
    cr.set_line_width(width)
    cr.move_to(x1, y1)
    cr.line_to(x2, y2)
    cr.stroke()


def paint_import(cr, w, h, t, s):
    """1. Waveform + pulse turning into chord blocks and solo chips."""
    cy = h * .5
    wave_w = w * .32
    bars = 14
    for i in range(bars):
        frac = i / (bars - 1)
        x = 18 + frac * (wave_w - 22)
        amp = (.25 + .65 * (0.5 + 0.5 * math.sin(t * 2 * math.pi * 2 + i * 0.75))) * (1 - abs(frac - 0.5) * 0.7)
        bh = h * .58 * amp
        _c(cr, s["primary"], .35 + .5 * amp)
        _rrect(cr, x - 2.25, cy - bh / 2, 4.5, bh, 3)
        cr.fill()
    mid_x, arrow_end = w * .42, w * .52
    _line(cr, mid_x, cy, arrow_end, cy, s["outline_variant"], 2)
    px = mid_x + (arrow_end - mid_x) * ((t * 3) % 1.0)
    _c(cr, s["primary"])
    cr.arc(px, cy, 4.5, 0, 2 * math.pi)
    cr.fill()
    right_left = w * .56
    right_w = w - right_left - 16
    chords = ("Em", "C", "G", "D")
    active = int(t * 4) % len(chords)
    bw = (right_w - 18) / 4
    for i, name in enumerate(chords):
        x = right_left + i * (bw + 6)
        on = i == active
        _c(cr, s["primary"] if on else s["surface_container_highest"])
        _rrect(cr, x, h * .20, bw, 34, 7)
        cr.fill()
        if not on:
            _c(cr, s["outline_variant"])
            _rrect(cr, x, h * .20, bw, 34, 7)
            cr.stroke()
        _text(cr, name, x + bw / 2, h * .20 + 17, s["on_primary"] if on else s["on_surface"], 12)
    line_y = h * .72
    _line(cr, right_left, line_y, right_left + right_w, line_y, s["on_surface_variant"], 1, .35)
    _line(cr, right_left, line_y + 12, right_left + right_w, line_y + 12, s["on_surface_variant"], 1, .35)
    frets = ((0.12, 0, "0"), (0.32, 0, "3"), (0.55, 1, "5"), (0.76, 0, "7"), (0.91, 1, "3"))
    for i, (fx, row, lbl) in enumerate(frets):
        cx, ny = right_left + fx * right_w, line_y + row * 12
        lit = int(t * 5) % len(frets) == i
        _c(cr, s["primary"] if lit else s["surface_container_high"])
        _rrect(cr, cx - 10, ny - 7.5, 20, 15, 6)
        cr.fill()
        _text(cr, lbl, cx, ny, s["on_primary"] if lit else s["on_surface"], 10)


def paint_timeline(cr, w, h, t, s):
    """2. A mini 3-lane timeline (chords, solo tab, notation) scrolling under a play line."""
    play_x = w * .32
    cycle = 4.0
    scroll = t * cycle
    pps = w / 3.2
    cr.save()
    cr.rectangle(0, 0, w, h)
    cr.clip()
    c_top, c_h = 10.0, 30.0
    chords = ("Em", "C", "G", "D")
    for rep in range(-1, 3):
        for i, name in enumerate(chords):
            st = rep * cycle + i
            x1 = play_x + (st - scroll) * pps + 2
            x2 = play_x + (st + 1 - scroll) * pps - 2
            if x2 < 0 or x1 > w:
                continue
            on = x1 <= play_x < x2
            _c(cr, s["primary"] if on else s["surface_container_high"])
            _rrect(cr, x1, c_top, x2 - x1, c_h, 6)
            cr.fill()
            if not on:
                _c(cr, s["outline_variant"])
                _rrect(cr, x1, c_top, x2 - x1, c_h, 6)
                cr.stroke()
            _text(cr, name, (x1 + x2) / 2, c_top + c_h / 2, s["on_primary"] if on else s["on_surface"], 11)
    s_top, s_gap = 52.0, 9.0
    for l in range(4):
        _line(cr, 10, s_top + l * s_gap, w - 10, s_top + l * s_gap, s["on_surface_variant"], 1, .35)
    n_top, n_gap = 98.0, 7.0
    for l in range(5):
        _line(cr, 10, n_top + l * n_gap, w - 10, n_top + l * n_gap, s["on_surface_variant"], 1, .38)
    notes = ((0.25, 0, "0", 3.0), (0.75, 1, "3", 2.0), (1.25, 0, "2", 2.5), (1.80, 2, "0", 1.5), (2.35, 1, "5", 1.0),
             (2.90, 0, "3", 2.0), (3.45, 2, "2", 3.5))
    for rep in range(-1, 3):
        for beat, string, fret, staff in notes:
            x = play_x + (rep * cycle + beat - scroll) * pps
            if x < -16 or x > w + 16:
                continue
            on = abs(x - play_x) < 16
            ty = s_top + string * s_gap
            _c(cr, s["primary"] if on else s["surface_container_highest"])
            _rrect(cr, x - 8.5, ty - 6.5, 17, 13, 5)
            cr.fill()
            _text(cr, fret, x, ty, s["on_primary"] if on else s["on_surface"], 9)
            ny = n_top + staff * n_gap
            col = s["primary"] if on else s["on_surface"]
            if on:
                _c(cr, s["primary"], .22)
                cr.arc(x, ny, 8, 0, 2 * math.pi)
                cr.fill()
            cr.save()
            cr.translate(x, ny)
            cr.rotate(-0.3)
            cr.scale(4.25, 3.1)
            _c(cr, col)
            cr.arc(0, 0, 1, 0, 2 * math.pi)
            cr.restore()
            cr.fill()
            up = staff >= 2
            sx = x + 3.6 if up else x - 3.6
            _line(cr, sx, ny, sx, ny - 18 if up else ny + 18, col, 1.3)
    _line(cr, play_x, 4, play_x, h - 4, s["on_surface"], 2)
    _c(cr, s["on_surface"])
    cr.move_to(play_x - 5, 4)
    cr.line_to(play_x + 5, 4)
    cr.line_to(play_x, 10)
    cr.close_path()
    cr.fill()
    cr.restore()


def paint_loop(cr, w, h, t, s):
    """3. Slow down & A–B loop: a playhead in an A–B region and speed pills."""
    left, right = 22.0, w - 22.0
    ty = h * .42
    ax, bx = left + (right - left) * .24, left + (right - left) * .76
    _c(cr, s["surface_container_high"])
    _rrect(cr, left, ty - 14, right - left, 28, 8)
    cr.fill()
    _c(cr, s["tertiary"], .16)
    cr.rectangle(ax, ty - 22, bx - ax, 44)
    cr.fill()
    _line(cr, ax, ty - 22, ax, ty + 22, s["tertiary"], 2)
    _line(cr, bx, ty - 22, bx, ty + 22, s["tertiary"], 2)
    _text(cr, "A", ax, ty - 31, s["tertiary"], 11)
    _text(cr, "B", bx, ty - 31, s["tertiary"], 11)
    head = ax + (bx - ax) * ((t * 2.5) % 1.0)
    cr.set_line_cap(1)
    _line(cr, head, ty - 20, head, ty + 20, s["primary"], 2.5)
    _c(cr, s["primary"])
    cr.arc(head, ty, 5.5, 0, 2 * math.pi)
    cr.fill()
    speeds = ("50 %", "75 %", "100 %")
    active = int(t * 3) % 3
    pw, gap = 56.0, 10.0
    sx = w / 2 - (pw * 3 + gap * 2) / 2
    py = h * .76
    for i, sp in enumerate(speeds):
        on = i == active
        x = sx + i * (pw + gap)
        _c(cr, s["primary"] if on else s["surface_container_highest"])
        _rrect(cr, x, py - 13, pw, 26, 7)
        cr.fill()
        _text(cr, sp, x + pw / 2, py, s["on_primary"] if on else s["on_surface"], 11)


def paint_capo(cr, w, h, t, s):
    """4. Easy capo: a capo slides onto fret 2 while a barre chord becomes an open Em."""
    phase = max(0.0, min(1.0, .5 - .5 * math.cos(t * 2 * math.pi)))
    easy = phase > 0.45
    fl, ft, fw, fh = 26.0, 22.0, w * .42, h - 44.0
    for i in range(6):
        y = ft + i * (fh / 5)
        _line(cr, fl, y, fl + fw, y, s["on_surface_variant"], 1.1, .45)
    for f in range(5):
        x = fl + f * (fw / 4)
        _line(cr, x, ft, x, ft + fh, s["outline_variant"], 3.5 if f == 0 else 1.2)
    capo_x = fl + (fw / 4) * (1.5 * phase)
    if phase > 0.05:
        _c(cr, s["primary"], .85 * phase)
        _rrect(cr, capo_x - 4.5, ft - 7, 9, fh + 14, 4)
        cr.fill()
    dot_x = fl + (fw / 4) * (2.5 + 1.0 * (1 - phase))
    for i in (1, 2):
        _c(cr, s["primary"])
        cr.arc(dot_x, ft + i * (fh / 5), 6, 0, 2 * math.pi)
        cr.fill()
    rx = w * .74
    _c(cr, s["surface_container_high"] if easy else s["primary"])
    _rrect(cr, rx - 39, h * .32 - 15, 78, 30, 8)
    cr.fill()
    _text(cr, "F#m", rx, h * .32, s["on_surface_variant"] if easy else s["on_primary"], 13)
    _text(cr, "↓", rx, h * .51, s.get("primary_text", s["primary"]), 14)
    _c(cr, s["primary"] if easy else s["surface_container_high"])
    _rrect(cr, rx - 39, h * .70 - 15, 78, 30, 8)
    cr.fill()
    _text(cr, "Em", rx, h * .70, s["on_primary"] if easy else s["on_surface_variant"], 13)


def paint_sheet(cr, w, h, t, s):
    """5. Sheet, AI check and export: chord pills with one fixed by the AI, a PDF and a .cho."""
    dl, dt, dw, dh = 24.0, 16.0, w * .52, h - 32
    _c(cr, s["surface_container_high"])
    _rrect(cr, dl, dt, dw, dh, 8)
    cr.fill()
    _c(cr, s["outline_variant"])
    _rrect(cr, dl, dt, dw, dh, 8)
    cr.stroke()
    fixed = (t * 2) % 1.0 > 0.45
    pills = ("G", "Em" if fixed else "C?", "C", "D")
    for i, p in enumerate(pills):
        px = dl + 16 + i * ((dw - 32) / 4)
        target = i == 1
        if target:
            _c(cr, s["primary"]) if fixed else _c(cr, s["tertiary"], .35)
        else:
            _c(cr, s["surface_container_highest"])
        _rrect(cr, px, dt + 16, 30, 20, 5)
        cr.fill()
        _text(cr, p, px + 15, dt + 26, s["on_primary"] if target and fixed else s["on_surface"], 10)
    for l in range(3):
        _c(cr, s["on_surface_variant"], .28)
        _rrect(cr, dl + 16, dt + 52 + l * 18, dw * (.48 if l == 2 else .74), 6, 3)
        cr.fill()
    rx = dl + dw + (w - dl - dw) / 2
    glow = .5 + .5 * math.sin(t * 2 * math.pi * 2)
    _c(cr, s["primary"], .16 + .16 * glow)
    _rrect(cr, rx - 36, h * .36 - 16, 72, 32, 8)
    cr.fill()
    _c(cr, s["primary"])
    cr.set_line_width(1.4)
    _rrect(cr, rx - 36, h * .36 - 16, 72, 32, 8)
    cr.stroke()
    _text(cr, "PDF", rx, h * .36, s.get("primary_text", s["primary"]), 12)
    _c(cr, s["surface_container_highest"])
    _rrect(cr, rx - 36, h * .66 - 14, 72, 28, 8)
    cr.fill()
    _text(cr, ".cho", rx, h * .66, s["on_surface_variant"], 11)


def paint_rhythm(cr, w, h, t, s):
    """6. Rhythm Practice: animated circular Groove Wheel (5/4) beside a live D/U/X strum strip."""
    cy = h * .50
    wheel_cx = w * .28
    wheel_r = min(h * .38, w * .19)
    beats = 5
    phase = (t * 2.0) % 1.0
    active = int(phase * beats) % beats

    _c(cr, s["outline_variant"], .55)
    cr.set_line_width(1.5)
    cr.arc(wheel_cx, cy, wheel_r, 0, 2 * math.pi)
    cr.stroke()
    _c(cr, s["surface_container_high"])
    cr.arc(wheel_cx, cy, wheel_r * .52, 0, 2 * math.pi)
    cr.fill()

    ang = -math.pi / 2 + phase * 2 * math.pi
    cr.set_line_cap(1)
    _line(cr, wheel_cx + math.cos(ang) * (wheel_r * .52), cy + math.sin(ang) * (wheel_r * .52),
          wheel_cx + math.cos(ang) * (wheel_r - 2), cy + math.sin(ang) * (wheel_r - 2), s["primary"], 2.4)

    for b in range(beats):
        a = -math.pi / 2 + (b / beats) * 2 * math.pi
        px, py = wheel_cx + math.cos(a) * wheel_r, cy + math.sin(a) * wheel_r
        on = b == active
        is_one = b == 0
        r = (10.0 if on else 8.5) if is_one else (9.0 if on else 7.2)
        if on:
            col = s["tertiary"] if is_one else s["primary"]
            _c(cr, col, .25)
            cr.arc(px, py, r + 4, 0, 2 * math.pi)
            cr.fill()
            _c(cr, col)
        elif is_one:
            _c(cr, s["tertiary"], .28)
        else:
            _c(cr, s["surface_container_highest"])
        cr.arc(px, py, r, 0, 2 * math.pi)
        cr.fill()
        on_fg = s.get("on_tertiary", theme.on_color(s["tertiary"])) if is_one else s["on_primary"]
        _text(cr, str(b + 1), px, py, on_fg if on else s["on_surface"], 9.5)
    _text(cr, "5/4", wheel_cx, cy, s["on_surface"], 11)

    right_left = w * .50
    right_w = w - right_left - 18
    strokes = ("D", "U", "X", "D", "U")
    cell_w = (right_w - 16) / len(strokes)
    for i, st in enumerate(strokes):
        x = right_left + i * (cell_w + 4)
        on = i == active
        _c(cr, s["primary"] if on else s["surface_container_highest"])
        _rrect(cr, x, h * .22, cell_w, 34, 7)
        cr.fill()
        if not on:
            _c(cr, s["outline_variant"])
            cr.set_line_width(1.0)
            _rrect(cr, x, h * .22, cell_w, 34, 7)
            cr.stroke()
        _text(cr, st, x + cell_w / 2, h * .22 + 17, s["on_primary"] if on else s["on_surface"], 12)
        pip_y = h * .68
        has_kick = i in (0, 3)
        has_snare = i in (2, 4)
        if has_kick:
            _c(cr, s["tertiary"] if on else s["primary"], 1.0 if on else .7)
        else:
            _c(cr, s["outline_variant"], .4)
        cr.arc(x + cell_w / 2, pip_y, 4.5 if has_kick else 2.8, 0, 2 * math.pi)
        cr.fill()
        if has_snare:
            _c(cr, s["primary"] if on else s["tertiary"], 1.0 if on else .7)
        else:
            _c(cr, s["outline_variant"], .35)
        cr.arc(x + cell_w / 2, pip_y + 14, 4.0 if has_snare else 2.4, 0, 2 * math.pi)
        cr.fill()


def paint_tuner(cr, w, h, t, s):
    """7. Tuner: mini semicircular cents gauge with a settling needle and string pills."""
    cx, cy = w * .34, h * .76
    r = min(h * .58, w * .26)
    sweep = math.pi * .82
    start_a = -math.pi * .5 - sweep * .5
    run = s.get("running", s["primary"])
    on_run = s.get("on_running", theme.on_color(run))

    # Track arc
    cr.set_line_cap(1)
    _c(cr, s["outline_variant"], .55)
    cr.set_line_width(6.0)
    cr.arc(cx, cy, r, start_a, start_a + sweep)
    cr.stroke()

    # In-tune green sweet spot
    sweet = sweep * .12
    _c(cr, run, .85)
    cr.set_line_width(7.5)
    cr.arc(cx, cy, r, -math.pi * .5 - sweet, -math.pi * .5 + sweet)
    cr.stroke()

    # Oscillating needle settling into tune
    cents = math.sin(t * 2 * math.pi * 2) * (1.0 - 0.72 * (0.5 + 0.5 * math.sin(t * 2 * math.pi)))
    in_tune = abs(cents) < 0.14
    needle_a = -math.pi * .5 + cents * (sweep * .45)
    col = run if in_tune else s["primary"]
    _line(cr, cx, cy, cx + math.cos(needle_a) * (r - 2), cy + math.sin(needle_a) * (r - 2), col, 2.5)
    _c(cr, col)
    cr.arc(cx, cy, 4.5, 0, 2 * math.pi)
    cr.fill()
    _text(cr, "A2", cx, cy + 16, run if in_tune else s.get("primary_text", s["primary"]), 12)

    # Right side: 6 string pills with active string glowing
    right_x = w * .60
    right_w = w - right_x - 16
    labels = ("E2", "A2", "D3", "G3", "B3", "E4")
    active = int(t * 6) % 6
    cw = (right_w - 12) / 3
    for i, name in enumerate(labels):
        col_i, row_i = i % 3, i // 3
        px = right_x + col_i * (cw + 6)
        py = h * .24 + row_i * 36
        on = i == active
        tuned = i < active
        if on:
            _c(cr, run if in_tune else s["primary"])
        elif tuned:
            _c(cr, run, .24)
        else:
            _c(cr, s["surface_container_highest"])
        _rrect(cr, px, py, cw, 26, 6)
        cr.fill()
        if not on:
            _c(cr, s["outline_variant"])
            cr.set_line_width(1.0)
            _rrect(cr, px, py, cw, 26, 6)
            cr.stroke()
        fg = (on_run if in_tune else s["on_primary"]) if on else s["on_surface"]
        _text(cr, name, px + cw / 2, py + 13, fg, 10)


class _Preview(Gtk.DrawingArea):
    def __init__(self, page: "HelpPage", painter):
        super().__init__()
        self.page = page
        self.painter = painter
        self.set_content_height(146)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def _draw(self, _area, cr, w, h):
        try:
            self.painter(cr, w, h, self.page.t, theme.color_scheme())
        except Exception:  # noqa: BLE001 - a preview must never break the page
            pass


def SHORTCUTS() -> tuple:  # noqa: N802 - a table, built in the language in effect
    """Every key Chords has (the Help card and Ctrl+?)."""
    return (
        (tr("Space"), tr("Play or pause Practice, or toggle Tuner mic")),
        ("← / →", tr("Jump to the previous or next chord")),
        ("P / N", tr("Jump to the previous or next phrase")),
        ("[ / ]", tr("5 % slower or faster (also − / +)")),
        ("L", tr("Set loop start A, then end B, then clear it")),
        (tr("Shift+L"), tr("Clear the loop")),
        (tr("Home") + " / R", tr("Restart Practice (or replay reference tone on Tuner)")),
        ("1…6", tr("Pluck a reference string (on the Tuner page)")),
        ("T", tr("Tap tempo (on the Rhythm page)")),
        (tr("Shift+drag"), tr("Loop the chords dragged over (on a Timeline lane)")),
        (tr("Ctrl+O"), tr("Open an audio file or chord sheet")),
        (tr("Ctrl+V"), tr("Paste a YouTube link, audio path or chord sheet")),
        ("Ctrl+1…8", tr("Library, Sheet, Practice, Tuner, Rhythm, Ask AI, Help, Settings")),
        (tr("Ctrl+L"), tr("Open Library")),
        (tr("Ctrl+,"), tr("Open Settings")),
        ("F1", tr("Open Help")),
        ("Ctrl+?", tr("Show the keyboard shortcuts")),
        ("F12", tr("Save a screenshot")),
        ("Ctrl+W", tr("Hide the window")),
        (tr("Esc"), tr("Close dialog, stop auto-scroll, go back or hide window")),
    )


class HelpPage:
    def __init__(self, home):
        self.home = home
        self.t = 0.35
        self.paused = False
        self.reduced = theme.reduced_motion()
        self._tick = 0
        self._start = None
        self._offset = 0.0
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.add_css_class("chords-page")
        actions = []
        self.motion = button("", "media-playback-pause-symbolic", kind="outlined", on_click=self.toggle_motion)
        if not self.reduced:
            actions.append(self.motion)
        actions.append(button(tr("Open Library"), "folder-music-symbolic", kind="tonal",
                              on_click=lambda: home.open("library")))
        root.append(window_header(tr("Help"), subtitle=tr("Interactive tour of Chords’ features and shortcuts."),
                                  actions=actions, on_back=home.back))
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.lg, margin_start=AppSpace.lg,
                       margin_end=AppSpace.lg, margin_top=AppSpace.lg, margin_bottom=AppSpace.lg)
        cards = (
            ("folder-music-symbolic", tr("Add any song"),
             tr("Drop an audio file, paste a YouTube link, record what your desktop plays with Listen, or ask the AI "
                "for chords."), paint_import),
            ("x-office-document-symbolic", tr("Chords, multi-instrument solos and notation"),
             tr("Synced guitar and piano chord diagrams, per-instrument solo timelines (guitar, violin, sax, trumpet, "
                "flute, keys) and notation scroll under the play line, with optional bass and drums cards. Stack or "
                "split side by side."), paint_timeline),
            ("media-playlist-repeat-symbolic", tr("Slow down and loop tricky bars"),
             tr("Practise at 40 %–120 % speed without changing the pitch, drag the lanes to scrub, and set an A–B "
                "loop over hard transitions."), paint_loop),
            ("starred-symbolic", tr("Easy capo and transpose"),
             tr("Turn on Easy to pick a capo that replaces hard barre chords with simple open shapes — the song still "
                "sounds in its original key."), paint_capo),
            ("audio-input-microphone-symbolic", tr("Tune guitar, violin, bass and ukulele"),
             tr("Use your microphone for live pitch detection or tap any peg to hear a reference tone, with preset "
                "tunings, Chromatic mode and adjustable A4 concert pitch."), paint_tuner),
            ("audio-x-generic-symbolic", tr("Practise rhythms, grooves and strumming"),
             tr("Train timing with built-in grooves (3/4, 4/4, 5/4, 6/8, 7/8), extract rhythms from songs, generate "
                "patterns with Ask AI, import web packs, or build your own in the 5-lane sequencer with Tap Tempo and "
                "Speed Trainer."), paint_rhythm),
            ("document-save-as-symbolic", tr("Edit, check with AI and export"),
             tr("Tweak the ChordPro sheet beside a live preview, let your AI helper suggest chord fixes, voicings and "
                "practice tips for any instrument, and export clean PDFs with solo tabs."), paint_sheet),
        )
        grid = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, min_children_per_line=1,
                           max_children_per_line=2, column_spacing=AppSpace.md, row_spacing=AppSpace.md)
        self.previews = []
        for ic, title, text, painter in cards:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            card.add_css_class("chords-help-card")
            card.set_overflow(Gtk.Overflow.HIDDEN)
            card.set_size_request(340, -1)
            pv = _Preview(self, painter)
            pv.add_css_class("chords-preview")
            self.previews.append(pv)
            card.append(pv)
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs, margin_start=AppSpace.md,
                            margin_end=AppSpace.md, margin_top=AppSpace.md, margin_bottom=AppSpace.md)
            head = Gtk.Box(spacing=AppSpace.sm)
            i = icon(ic, 18)
            i.add_css_class("chords-accent")
            head.append(i)
            head.append(label(title, "chords-strong", wrap=True))
            words.append(head)
            words.append(label(text, "chords-dim chords-small", wrap=True))
            card.append(words)
            grid.append(card)
            card.get_parent().set_focusable(False)
        body.append(grid)

        shortcuts = SHORTCUTS()
        keys = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, min_children_per_line=1,
                           max_children_per_line=2, column_spacing=AppSpace.xl, row_spacing=AppSpace.sm)
        for k, desc in shortcuts:
            row = Gtk.Box(spacing=AppSpace.md)
            key = label(k, "chords-key", xalign=0.5)
            key.set_size_request(74, -1)
            row.append(key)
            d = label(desc, "chords-small", wrap=True)
            d.set_hexpand(True)
            row.append(d)
            keys.append(row)
            row.get_parent().set_focusable(False)
        self.shortcuts_card = section_card(tr("Keyboard shortcuts"), keys)
        body.append(self.shortcuts_card)
        self.scroll = scrolled(body)
        root.append(self.scroll)
        self.widget = root
        self._sync_label()
        theme.on_change(self._redraw)

    def _redraw(self):
        for p in self.previews:
            p.queue_draw()

    def _sync_label(self):
        from ui.app_look import set_button_label
        playing = not self.reduced and not self.paused
        set_button_label(self.motion, tr("Pause previews") if playing else tr("Play previews"),
                         "media-playback-pause-symbolic" if playing else "media-playback-start-symbolic")

    def toggle_motion(self):
        self.paused = not self.paused
        self._sync_label()
        if self.paused:
            self._stop()
        else:
            self._run()

    def _run(self):
        if self._tick or self.reduced or self.paused:
            return
        self._start = None
        self._tick = self.widget.add_tick_callback(self._on_tick)

    def _stop(self):
        if self._tick:
            self.widget.remove_tick_callback(self._tick)
            self._tick = 0
            self._offset = self.t

    def _on_tick(self, _w, clock):
        now = clock.get_frame_time()
        if self._start is None:
            self._start = now - int(self._offset * CYCLE_US)
        self.t = ((now - self._start) % CYCLE_US) / CYCLE_US
        self._redraw()
        return True

    def shown(self):
        self.reduced = theme.reduced_motion()
        self._run()

    def show_shortcuts(self) -> None:
        """Ctrl+? : scrolled down to the keyboard shortcuts (the last card)."""
        def go():
            adj = self.scroll.get_vadjustment()
            adj.set_value(max(0.0, adj.get_upper() - adj.get_page_size()))
            return GLib.SOURCE_REMOVE
        GLib.idle_add(go)

    def hidden(self):
        self._stop()

    def reset_for_close(self):
        self._stop()

    def dispose(self):
        self._stop()
        theme.off_change(self._redraw)
