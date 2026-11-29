"""Band instrument timeline painters for Practice (port of band_lanes.dart).

- BassLanePainter: 4-string bass tab (G D A E, high G on top), fret chips with sustain bars,
  lighting up under the play line.
- DrumsLanePainter: 3 rows (Hi-hat ×, Snare ◆, Kick ●) scaled by hit velocity, flashing as the
  hits cross the play line.
- ViolinLanePainter: 4 strings (high E on top) with spelled pitch chips, sustain bars and the
  position shifts (III / V / VII).
- KeysLanePainter: a pitch ribbon for keys / winds / lead melodies.
"""

from __future__ import annotations

import cairo

from ui.chord_diagram import circle, draw_text, fill_rrect, line, measure_text, rgba, set_color, stroke_rrect
from ui.timeline_view import (SPACE_SM, LanePainter, SoloLanePainter, TimelineGeometry, chip_text, draw_chip,
                              first_note_from, paint_play_line, paint_timeline_grid)


def _first_from(items, t: float, attr: str = "start") -> int:
    lo, hi = 0, len(items)
    while lo < hi:
        mid = (lo + hi) >> 1
        if getattr(items[mid], attr) < t:
            lo = mid + 1
        else:
            hi = mid
    return lo


def spell_midi(midi: int, naming=None, prefer_flat: bool = False) -> str:
    """A MIDI pitch spelled with its octave (69 → ``A4``, 66 → ``F#4`` or ``Sol#4``)."""
    from chords.theory import Note
    n = Note(midi % 12, prefer_flat=prefer_flat)
    name = n.spell(naming=naming) if naming is not None else n.spell()
    return f"{name}{midi // 12 - 1}"


def roman_position(pos: int) -> str:
    return {3: "III", 5: "V", 7: "VII"}.get(pos, "")


def _gutter_labels(cr, labels, ys, size, scheme, height):
    sizes = [measure_text(t, size, weight=600) for t in labels]
    gutter = max(w for w, _ in sizes) + 10
    cr.rectangle(0, 0, gutter, height)
    set_color(cr, scheme["surface_container_low"], .92)
    cr.fill()
    for t, y, (_w, h) in zip(labels, ys, sizes):
        draw_text(cr, t, 5, y - h / 2, size, scheme["on_surface_variant"], weight=600)
    return gutter


def _kind_name(kind) -> str:
    return f"{getattr(kind, 'name', kind)}".lower().split(".")[-1]


class BassLanePainter(LanePainter):
    """4-string bass tab lane (high G on top, low E at the bottom)."""

    LABELS = ["E", "A", "D", "G"]

    def __init__(self, clock, seconds, scheme, *, radius: float = 0, scale: float = 1.0, fret_size: float = 12,
                 label_size: float = 11):
        super().__init__(clock, seconds, scheme, radius=radius, scale=scale)
        self.fret_size = fret_size
        self.label_size = label_size

    @staticmethod
    def min_height(scale: float = 1.0) -> float:
        chip = chip_text(scale)
        return 3 * chip * 1.15 + 2 * (chip / 2 + 6)

    def _pad(self, height: float) -> float:
        return max(max(SPACE_SM, height * .10), chip_text(self.scale, self.fret_size) / 2 + 4)

    def string_y(self, string: int, height: float) -> float:
        pad = self._pad(height)
        gap = (height - 2 * pad) / 3
        return pad + (3 - string) * gap

    @property
    def current(self) -> int:
        """The sounding bass note (index into ``p.bass_tab``), -1 when none."""
        return self.p.bass_note_at(self.clock.highlight)

    def paint(self, cr, width: float, height: float) -> None:
        p, s = self.p, self.scheme
        g = TimelineGeometry(width, self.seconds, self.clock.t)
        self.background(cr, width, height)
        cr.save()
        self.clip(cr, width, height)
        paint_timeline_grid(cr, width, height, g, p, s, preview=self.preview)

        def strings(c, w, h):
            for st in range(4):
                y = self.string_y(st, h)
                line(c, 0, y, w, y, rgba(s["on_surface_variant"], .48), 1.2 + (3 - st) * .25)
        self.layer(cr, "strings", width, height, strings)
        pad = self._pad(height)
        gap = (height - 2 * pad) / 3
        chip_h = min(gap * .88, chip_text(self.scale, self.fret_size))
        lit = self.current
        notes = p.bass_tab
        i = _first_from(notes, g.from_ - 30)
        while i < len(notes) and notes[i].start <= g.to:
            n = notes[i]
            idx = i
            i += 1
            x1, x2 = g.x_of(n.start), g.x_of(n.end)
            if x2 < -40:
                continue
            y = self.string_y(n.string, height)
            on = idx == lit
            past = n.end <= self.clock.highlight
            if x2 - x1 > chip_h:
                fill_rrect(cr, x1, y - chip_h * .20, x2 - x1, chip_h * .40, chip_h * .20,
                           rgba(s["secondary"], .75 if on else (.16 if past else .34)))
            draw_chip(cr, x1, y, chip_h, f"{n.fret}", self.fret_size * self.scale,
                      fill=s["primary"] if on else (s["surface_container_high"] if past else s["surface_container_highest"]),
                      stroke=s["primary"] if on else rgba(s["outline"], .4 if past else .8),
                      text_color=s["on_primary"] if on else (s["on_surface_variant"] if past else s["on_surface"]),
                      radius=self.radius if self.radius else chip_h / 2, device_scale=self.device_scale)
        ys = [self.string_y(k, height) for k in range(4)]
        size = self.label_size * self.scale
        gw = max(w for w, _ in (measure_text(t, size, weight=600) for t in self.LABELS)) + 10
        self.layer(cr, "gutter", gw, height, lambda c, _w, h: _gutter_labels(c, self.LABELS, ys, size, s, h), gw)
        cr.restore()
        paint_play_line(cr, width, height, g, s)


class DrumsLanePainter(LanePainter):
    """3-row drums / groove lane (Hi-hat ×, Snare ◆, Kick ●)."""

    def __init__(self, clock, seconds, scheme, *, radius: float = 0, scale: float = 1.0, label_size: float = 11,
                 hat_label: str = "Hat", snare_label: str = "Snare", kick_label: str = "Kick"):
        super().__init__(clock, seconds, scheme, radius=radius, scale=scale)
        self.label_size = label_size
        self.labels = [hat_label, snare_label, kick_label]

    @staticmethod
    def min_height(scale: float = 1.0) -> float:
        return max(76.0, 12 * scale * 5.6)

    @staticmethod
    def row_y(row: int, height: float) -> float:
        pad = max(14.0, height * .20)
        gap = (height - 2 * pad) / 2
        return pad + row * gap

    @staticmethod
    def row_of(kind) -> int:
        return {"hat": 0, "snare": 1, "kick": 2}.get(_kind_name(kind), 0)

    def paint(self, cr, width: float, height: float) -> None:
        p, s = self.p, self.scheme
        g = TimelineGeometry(width, self.seconds, self.clock.t)
        self.background(cr, width, height)
        cr.save()
        self.clip(cr, width, height)
        paint_timeline_grid(cr, width, height, g, p, s, preview=self.preview)
        for r in range(3):
            y = self.row_y(r, height)
            line(cr, 0, y, width, y, rgba(s["on_surface_variant"], .35), 1)
        hits = p.drums
        i = _first_from(hits, g.from_, "time")
        hl = self.clock.highlight
        while i < len(hits) and hits[i].time <= g.to:
            h = hits[i]
            i += 1
            x = g.x_of(h.time)
            kind = _kind_name(h.kind)
            y = self.row_y(self.row_of(h.kind), height)
            on = abs(h.time - hl) <= 0.085
            past = h.time < hl - 0.085
            r = (4.0 + 3.2 * h.velocity) * (1.25 if on else 1.0)
            if on:
                col = s["primary"]
            elif past:
                col = rgba(s["on_surface_variant"], .42)
            else:
                col = {"kick": rgba(s["primary"], .88), "snare": rgba(s["tertiary"], .90)}.get(
                    kind, rgba(s["on_surface"], .78))
            if on:
                circle(cr, x, y, r * 1.9, rgba(s["primary"], .22))
            if kind == "kick":
                circle(cr, x, y, r, col)
            elif kind == "snare":
                d = r * 1.15
                cr.new_path()
                cr.move_to(x, y - d)
                cr.line_to(x + d, y)
                cr.line_to(x, y + d)
                cr.line_to(x - d, y)
                cr.close_path()
                set_color(cr, col)
                cr.fill()
            else:
                d = r * .85
                line(cr, x - d, y - d, x + d, y + d, col, 2.1 if on else 1.6, cairo.LINE_CAP_ROUND)
                line(cr, x + d, y - d, x - d, y + d, col, 2.1 if on else 1.6, cairo.LINE_CAP_ROUND)
        _gutter_labels(cr, self.labels, [self.row_y(r, height) for r in range(3)], self.label_size * self.scale, s,
                       height)
        cr.restore()
        paint_play_line(cr, width, height, g, s)


class ViolinLanePainter(LanePainter):
    """4-string violin solo lane (high E on top down to G): spelled pitch chips, sustain bars and
    the position shifts (III / V / VII)."""

    LABELS = ["G", "D", "A", "E"]

    def __init__(self, clock, seconds, scheme, *, radius: float = 0, scale: float = 1.0, fret_size: float = 12,
                 label_size: float = 11, talking: str = "Talking", naming=None):
        super().__init__(clock, seconds, scheme, radius=radius, scale=scale)
        self.fret_size = fret_size
        self.label_size = label_size
        self.talking = talking
        self.naming = naming

    @staticmethod
    def min_height(scale: float = 1.0) -> float:
        chip = chip_text(scale)
        return 3 * chip * 1.2 + 2 * (chip / 2 + 8)

    def _pad(self, height: float) -> float:
        return max(max(SPACE_SM, height * .11), chip_text(self.scale, self.fret_size) / 2 + 5)

    def string_y(self, string: int, height: float) -> float:
        pad = self._pad(height)
        gap = (height - 2 * pad) / 3
        return pad + (3 - string) * gap

    @property
    def current(self) -> int:
        return self.p.violin_note_at(self.clock.highlight)

    def paint(self, cr, width: float, height: float) -> None:
        p, s = self.p, self.scheme
        g = TimelineGeometry(width, self.seconds, self.clock.t)
        self.background(cr, width, height)
        cr.save()
        self.clip(cr, width, height)
        for sec in p.solos:
            inst = getattr(sec, "instrument", None)
            if inst is not None and inst != "violin":
                continue
            x1, x2 = g.x_of(sec.start), g.x_of(sec.end)
            if x2 < 0 or x1 > width:
                continue
            cr.rectangle(x1, 0, x2 - x1, height)
            set_color(cr, s["tertiary"], .10)
            cr.fill()
        lsize = self.label_size * self.scale
        gutter = max(measure_text(t, lsize, weight=600)[0] for t in self.LABELS) + 10
        for sec in p.talks:
            x1, x2 = g.x_of(sec.start), g.x_of(sec.end)
            if x2 < 0 or x1 > width:
                continue
            cr.rectangle(x1, 0, x2 - x1, height)
            set_color(cr, s["on_surface_variant"], .08)
            cr.fill()
            self.talk_label(cr, self.talking, x1, x2, gutter, self.label_size)
        paint_timeline_grid(cr, width, height, g, p, s, preview=self.preview)
        for st in range(4):
            y = self.string_y(st, height)
            line(cr, 0, y, width, y, rgba(s["on_surface_variant"], .46), 1.0 + (3 - st) * .20)
        pad = self._pad(height)
        gap = (height - 2 * pad) / 3
        chip_h = min(gap * .86, chip_text(self.scale, self.fret_size))
        lit = self.current
        notes = p.violin_notes
        flags = p.violin_in_talk
        key = p.sounding_key
        prefer_flat = bool(key is not None and getattr(key.root, "prefer_flat", False))
        last_pos = 1
        i = _first_from(notes, g.from_ - 30)
        while i < len(notes) and notes[i].start <= g.to:
            n = notes[i]
            idx = i
            i += 1
            x1, x2 = g.x_of(n.start), g.x_of(n.end)
            if x2 < -40:
                continue
            y = self.string_y(n.string, height)
            on = idx == lit
            past = n.end <= self.clock.highlight
            talk = idx < len(flags) and flags[idx]
            if x2 - x1 > chip_h:
                fill_rrect(cr, x1, y - chip_h * .20, x2 - x1, chip_h * .40, chip_h * .20,
                           rgba(s["tertiary"], .78 if on else (.10 if talk else (.16 if past else .34))))
            open_string = getattr(n, "semitones", 1) == 0
            draw_chip(cr, x1, y, chip_h, spell_midi(n.midi, self.naming, prefer_flat), self.fret_size * self.scale * .92,
                      fill=s["primary"] if on else (SoloLanePainter.talk_chip(s) if talk else
                                                    (s["surface_container_high"] if past else s["surface_container_highest"])),
                      stroke=s["primary"] if on else (s["tertiary"] if open_string else
                                                      rgba(s["outline"], .25 if talk else (.4 if past else .8))),
                      text_color=s["on_primary"] if on else (rgba(s["on_surface_variant"], .55) if talk else
                                                             (s["on_surface_variant"] if past else s["on_surface"])),
                      radius=self.radius if self.radius else chip_h / 2, stroke_width=1.5 if open_string else 1.0,
                      device_scale=self.device_scale)
            pos = getattr(n, "position", 0)
            if pos >= 3 and pos != last_pos:
                label = roman_position(pos)
                if label:
                    tw, th = measure_text(label, 9, weight=700)
                    draw_text(cr, label, x1 - tw / 2, max(1.0, y - chip_h / 2 - th), 9, s["tertiary"], weight=700)
            if pos > 0:
                last_pos = pos
        _gutter_labels(cr, self.LABELS, [self.string_y(k, height) for k in range(4)], lsize, s, height)
        cr.restore()
        paint_play_line(cr, width, height, g, s)


class KeysLanePainter(LanePainter):
    """Pitch-ribbon lane for keys / winds / lead melodies."""

    def __init__(self, clock, seconds, scheme, *, radius: float = 0, scale: float = 1.0, fret_size: float = 12,
                 label_size: float = 11, naming=None, instrument: str = "keys"):
        super().__init__(clock, seconds, scheme, radius=radius, scale=scale)
        self.fret_size = fret_size
        self.label_size = label_size
        self.naming = naming
        self.instrument = instrument

    @property
    def current(self) -> int:
        p = self.p
        return p.melody_note_at(p.melody_for(self.instrument), self.clock.highlight)

    @staticmethod
    def min_height(scale: float = 1.0) -> float:
        return max(88.0, 12 * scale * 6.5)

    def paint(self, cr, width: float, height: float) -> None:
        p, s = self.p, self.scheme
        g = TimelineGeometry(width, self.seconds, self.clock.t)
        self.background(cr, width, height)
        cr.save()
        self.clip(cr, width, height)
        paint_timeline_grid(cr, width, height, g, p, s, preview=self.preview)
        notes = p.melody_for(self.instrument)
        lo_m, hi_m = 48, 84
        if notes:
            mn = min(n.midi for n in notes)
            mx = max(n.midi for n in notes)
            lo_m = max(24, mn - 3)
            hi_m = min(108, max(mx + 3, lo_m + 12))
        pad = max(12.0, height * .12)

        def midi_y(mv: int) -> float:
            frac = max(0.0, min(1.0, (mv - lo_m) / max(1, hi_m - lo_m)))
            return height - pad - frac * (height - 2 * pad)

        lsize = self.label_size * self.scale
        c_labels = []
        mv = ((lo_m + 11) // 12) * 12
        while mv <= hi_m:
            y = midi_y(mv)
            line(cr, 0, y, width, y, rgba(s["on_surface_variant"], .32), 1)
            c_labels.append((y, spell_midi(mv, self.naming)))
            mv += 12
        chip_h = min(20.0, chip_text(self.scale, self.fret_size))
        lit = self.current
        key = p.sounding_key
        prefer_flat = bool(key is not None and getattr(key.root, "prefer_flat", False))
        hl = self.clock.highlight
        from ui.chord_diagram import layout_size, text_layout
        from gi.repository import PangoCairo
        for i, n in enumerate(notes):
            if n.start > g.to:
                break
            if n.end < g.from_ - 2:
                continue
            x1, x2 = g.x_of(n.start), g.x_of(n.end)
            y = midi_y(n.midi)
            on = i == lit
            past = n.end <= hl
            bar_w = max(chip_h, x2 - x1)
            r = min(self.radius, chip_h / 2) if self.radius else chip_h / 2
            fill_rrect(cr, x1, y - chip_h / 2, bar_w, chip_h, r,
                       s["primary"] if on else (s["surface_container_high"] if past else s["surface_container_highest"]))
            stroke_rrect(cr, x1, y - chip_h / 2, bar_w, chip_h, r,
                         s["primary"] if on else rgba(s["outline"], .4 if past else .8), 1)
            lay = text_layout(cr, spell_midi(n.midi, self.naming, prefer_flat), self.fret_size * self.scale * .88,
                              weight=700, max_width=max(0.0, bar_w - 6))
            _tw, th = layout_size(lay)
            set_color(cr, s["on_primary"] if on else (s["on_surface_variant"] if past else s["on_surface"]))
            cr.move_to(x1 + 4, y - th / 2)
            PangoCairo.show_layout(cr, lay)
            cr.new_path()
        if c_labels:
            _gutter_labels(cr, [t for _y, t in c_labels], [y for y, _t in c_labels], lsize, s, height)
        cr.restore()
        paint_play_line(cr, width, height, g, s)


__all__ = ["BassLanePainter", "DrumsLanePainter", "ViolinLanePainter", "KeysLanePainter", "spell_midi",
           "roman_position", "first_note_from"]
