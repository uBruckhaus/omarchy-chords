"""The family's layout kit (port of app_look.dart): spacing steps, window header and footer, section
cards, setting rows, plus the small GTK builders every page uses (labels, buttons, icons, chips,
menus). Untrusted text always goes in as plain text (never markup)."""
from __future__ import annotations

import re

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from ui.core_bridge import tr  # noqa: E402


class AppSpace:
    xs, sm, md, lg, xl = 4, 8, 12, 16, 24


def css(widget: Gtk.Widget, *classes: str) -> Gtk.Widget:
    for c in classes:
        for part in c.split():
            widget.add_css_class(part)
    return widget


def label(text: str = "", *classes: str, xalign: float = 0.0, wrap: bool = False, ellipsize: bool = False,
          selectable: bool = False, lines: int = 0, max_chars: int = 0, justify_center: bool = False) -> Gtk.Label:
    """A plain-text label (markup off: titles, artists and AI answers are untrusted)."""
    lbl = Gtk.Label(label=text or "", xalign=xalign, use_markup=False)
    if wrap:
        lbl.set_wrap(True)
        lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        lbl.set_natural_wrap_mode(Gtk.NaturalWrapMode.WORD)
    if ellipsize:
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        lbl.set_max_width_chars(max_chars or 1)
    elif max_chars:
        lbl.set_max_width_chars(max_chars)
    if lines:
        lbl.set_lines(lines)
    if selectable:
        lbl.set_selectable(True)
    if justify_center:
        lbl.set_justify(Gtk.Justification.CENTER)
    css(lbl, *classes)
    return lbl


def icon(name: str | None, size: int = 16) -> Gtk.Widget:
    """An Adwaita symbolic icon, or `nf:<glyph>` as a Nerd Font glyph."""
    if name and name.startswith("nf:"):
        lbl = Gtk.Label(label=name[3:])
        lbl.add_css_class("chords-glyph")
        attrs = Pango.AttrList()
        attrs.insert(Pango.attr_size_new_absolute(int(size * Pango.SCALE)))
        lbl.set_attributes(attrs)
        return lbl
    img = Gtk.Image.new_from_icon_name(name or "image-missing-symbolic")
    img.set_pixel_size(size)
    return img


def button(text: str | None = None, icon_name: str | None = None, *, kind: str = "outlined", on_click=None,
           tooltip: str | None = None, icon_size: int = 16, sensitive: bool = True) -> Gtk.Button:
    """kind: filled, tonal, outlined, text, icon, chip."""
    b = Gtk.Button()
    box = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
    if icon_name:
        box.append(icon(icon_name, icon_size))
    if text:
        box.append(Gtk.Label(label=text, use_markup=False))
    b.set_child(box)
    css(b, f"chords-{kind}")
    if tooltip:
        b.set_tooltip_text(tooltip)
    if on_click is not None:
        b.connect("clicked", lambda *_a: on_click())
    b.set_sensitive(sensitive)
    return b


def set_button_label(b: Gtk.Button, text: str | None = None, icon_name: str | None = None, icon_size: int = 16) -> None:
    box = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
    if icon_name:
        box.append(icon(icon_name, icon_size))
    if text:
        box.append(Gtk.Label(label=text, use_markup=False))
    b.set_child(box)


def spinner(size: int = 16) -> Gtk.Spinner:
    sp = Gtk.Spinner()
    sp.set_size_request(size, size)
    sp.start()
    return sp


def chip(text: str, icon_name: str | None = None, *, active: bool = False, on_toggled=None,
         tooltip: str | None = None) -> Gtk.ToggleButton:
    """A filter/choice chip; `on_toggled(active)`."""
    b = Gtk.ToggleButton()
    box = Gtk.Box(spacing=5)
    if icon_name:
        box.append(icon(icon_name, 15))
    box.append(Gtk.Label(label=text, use_markup=False))
    b.set_child(box)
    b.add_css_class("chords-chip")
    b.set_active(active)
    if tooltip:
        b.set_tooltip_text(tooltip)
    if on_toggled is not None:
        b.connect("toggled", lambda w: on_toggled(w.get_active()))
    return b


def flow(spacing: int = AppSpace.sm, run_spacing: int | None = None) -> Gtk.FlowBox:
    """Dart's Wrap: children flow into lines."""
    f = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False)
    f.set_column_spacing(spacing)
    f.set_row_spacing(spacing if run_spacing is None else run_spacing)
    f.set_max_children_per_line(64)
    f.set_activate_on_single_click(False)
    return f


def flow_add(f: Gtk.FlowBox, w: Gtk.Widget) -> None:
    f.append(w)
    child = w.get_parent()
    if isinstance(child, Gtk.FlowBoxChild):
        child.set_focusable(False)
        child.set_halign(Gtk.Align.START)


def clear(box) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        if isinstance(box, Gtk.FlowBox):
            box.remove(child)
        else:
            box.remove(child)
        child = nxt


def rule() -> Gtk.Separator:
    s = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
    s.add_css_class("chords-rule")
    return s


def window_header(title: str, *, subtitle: str | None = None, actions=(), on_back=None,
                  back_tooltip: str | None = None) -> Gtk.Box:
    """The top of every side page: title, an optional line under it, actions, and Back at the right.
    Esc does what Back does where it is used."""
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    row = Gtk.Box(spacing=AppSpace.sm)
    row.add_css_class("chords-header")
    heading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs, hexpand=True)
    heading.append(label(title, "chords-title", ellipsize=True))
    if subtitle:
        heading.append(label(subtitle, "chords-subtitle chords-small", wrap=True))
    row.append(heading)
    for a in actions:
        a.set_valign(Gtk.Align.CENTER)
        row.append(a)
    back = button(tr("Back"), "go-previous-symbolic", kind="text", on_click=on_back,
                  tooltip=back_tooltip or tr("Back (Esc)"))
    back.set_valign(Gtk.Align.CENTER)
    back.set_sensitive(on_back is not None)
    row.append(back)
    outer.append(row)
    outer.append(rule())
    outer.back_button = back
    return outer


def window_footer(leading: Gtk.Widget | None = None, children=()) -> Gtk.Box:
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    outer.append(rule())
    row = Gtk.Box(spacing=AppSpace.md)
    row.add_css_class("chords-footer")
    if leading is not None:
        leading.set_hexpand(True)
        row.append(leading)
    for c in children:
        row.append(c)
    outer.append(row)
    return outer


def section_card(title: str | None, child: Gtk.Widget, trailing: Gtk.Widget | None = None,
                 padding: int = AppSpace.md) -> Gtk.Box:
    """A group of things that belong together: a title band, then its body."""
    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    card.add_css_class("chords-card")
    card.set_overflow(Gtk.Overflow.HIDDEN)
    if title is not None:
        band = Gtk.Box(spacing=AppSpace.sm, margin_start=AppSpace.md, margin_end=AppSpace.sm, margin_top=AppSpace.sm,
                       margin_bottom=AppSpace.sm)
        band.append(_title(title))
        if trailing is not None:
            band.append(trailing)
        card.append(band)
        card.append(rule())
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_start=padding, margin_end=padding, margin_top=padding,
                   margin_bottom=padding)
    body.append(child)
    card.append(body)
    return card


def _title(text: str) -> Gtk.Label:
    lbl = label(text, "chords-strong", ellipsize=True)
    lbl.set_hexpand(True)
    return lbl


def setting_row(title: str, control: Gtk.Widget, subtitle: str | None = None) -> Gtk.Box:
    """A row with its words at the left and its control at the right."""
    row = Gtk.Box(spacing=AppSpace.md, margin_top=AppSpace.xs, margin_bottom=AppSpace.xs)
    words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
    words.append(label(title, wrap=True))
    if subtitle:
        words.append(label(subtitle, "chords-dim chords-small", wrap=True))
    row.append(words)
    control.set_valign(Gtk.Align.CENTER)
    row.append(control)
    return row


def scrolled(child: Gtk.Widget, *, hscroll: bool = False) -> Gtk.ScrolledWindow:
    sw = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
    sw.set_policy(Gtk.PolicyType.AUTOMATIC if hscroll else Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    sw.set_child(child)
    return sw


def dropdown(choices: list[tuple[object, str]], value, on_changed, *, tooltip: str | None = None,
             max_chars: int = 0) -> Gtk.DropDown:
    """A compact drop-down over (value, label) pairs; `on_changed(value)`."""
    labels = [c[1] for c in choices]
    dd = Gtk.DropDown.new_from_strings(labels)
    values = [c[0] for c in choices]
    try:
        dd.set_selected(values.index(value))
    except ValueError:
        dd.set_selected(0)
    if tooltip:
        dd.set_tooltip_text(tooltip)
    dd.values = values
    dd.ready = True

    def changed(w, _p):
        if not getattr(w, "ready", False):
            return
        i = w.get_selected()
        if 0 <= i < len(values):
            on_changed(values[i])
    dd.connect("notify::selected", changed)
    return dd


def menu_button(entries, *, icon_name: str = "view-more-symbolic", tooltip: str | None = None) -> Gtk.MenuButton:
    """A ⋮ button with a popover of entries: (label, icon, callback, kind) or None for a separator.
    `entries` may be a function called each time the menu opens."""
    mb = Gtk.MenuButton()
    mb.set_child(icon(icon_name, 16))
    mb.add_css_class("chords-icon")
    if tooltip:
        mb.set_tooltip_text(tooltip)
    pop = Gtk.Popover()
    pop.set_has_arrow(False)
    mb.set_popover(pop)

    def fill():
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=4, margin_bottom=4,
                      margin_start=4, margin_end=4)
        for e in (entries() if callable(entries) else entries):
            if e is None:
                box.append(Gtk.Separator())
                continue
            text, icon_n, cb = e[0], e[1], e[2]
            kind = e[3] if len(e) > 3 else ""
            b = Gtk.Button()
            row = Gtk.Box(spacing=AppSpace.sm)
            row.append(icon(icon_n, 16))
            row.append(Gtk.Label(label=text, xalign=0, use_markup=False))
            b.set_child(row)
            b.add_css_class("chords-menu-item")
            if kind:
                b.add_css_class(f"chords-{kind}")

            def clicked(_w, cb=cb):
                pop.popdown()
                GLib.idle_add(lambda: (cb(), GLib.SOURCE_REMOVE)[1])
            b.connect("clicked", clicked)
            box.append(b)
        pop.set_child(box)
    # filled when it opens (a Library row's menu is never built for rows nobody opens)
    pop.connect("show", lambda *_a: fill())
    return mb


def popup_menu(parent: Gtk.Widget, x: float, y: float, entries) -> Gtk.Popover:
    """A context menu at (x, y) of `parent` (right click)."""
    pop = Gtk.Popover()
    pop.set_has_arrow(False)
    pop.set_parent(parent)
    rect = Gdk.Rectangle()
    rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
    pop.set_pointing_to(rect)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=4, margin_bottom=4, margin_start=4,
                  margin_end=4)
    for text, sub, icon_n, cb, enabled in entries:
        b = Gtk.Button()
        row = Gtk.Box(spacing=10)
        row.append(icon(icon_n, 18))
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        words.append(label(text, "chords-strong"))
        if sub:
            words.append(label(sub, "chords-dim chords-tiny", wrap=True, max_chars=40))
        row.append(words)
        b.set_child(row)
        b.add_css_class("chords-menu-item")
        b.set_sensitive(enabled)

        def clicked(_w, cb=cb):
            pop.popdown()
            GLib.idle_add(lambda: (cb(), GLib.SOURCE_REMOVE)[1])
        b.connect("clicked", clicked)
        box.append(b)
    pop.set_child(box)
    pop.connect("closed", lambda p: GLib.idle_add(lambda: (p.unparent() if p.get_parent() else None,
                                                           GLib.SOURCE_REMOVE)[1]))
    pop.popup()
    return pop


MAX_FIELD_PASTE = 1024 * 1024
FOREIGN_READ_SECONDS = 10      # a clipboard or drop offer of another program must arrive within this
TEXT_MIMES = ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain")
_FIELD_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def read_stream_bounded(stream, limit: int, done, timeout: float = FOREIGN_READ_SECONDS) -> None:
    """Reads a Gio.InputStream that another program fills (a clipboard or drop offer) in 64 KiB
    pieces, never more than `limit` bytes and never longer than `timeout` seconds: `done(data, None)`
    at its end, `done(None, "too_long")` past the limit, `done(None, <message>)` when it fails or
    stalls. The stream is closed either way; `done` is called exactly once."""
    from gi.repository import Gio
    cancel = Gio.Cancellable()
    chunks: list[bytes] = []
    state = {"total": 0, "finished": False, "timer": 0}

    def finish(data, problem):
        if state["finished"]:
            return
        state["finished"] = True
        if state["timer"]:
            GLib.source_remove(state["timer"])
            state["timer"] = 0
        try:
            stream.close_async(GLib.PRIORITY_DEFAULT, None, None)
        except Exception:  # noqa: BLE001 - closing is best effort
            pass
        done(data, problem)

    def expired():
        # the pending read ends at once as cancelled (`more` then finishes with "timeout"); the
        # stream is never closed while a read is still pending on it
        state["timer"] = 0
        state["timed_out"] = True
        cancel.cancel()
        return GLib.SOURCE_REMOVE

    def more(s, result):
        try:
            data = s.read_bytes_finish(result).get_data() or b""
        except GLib.Error as e:
            finish(None, "timeout" if state.get("timed_out") else (e.message or "error"))
            return
        if state["finished"]:
            return
        state["total"] += len(data)
        if state["total"] > limit:
            finish(None, "too_long")
            return
        if not data:
            finish(b"".join(chunks), None)
            return
        chunks.append(data)
        s.read_bytes_async(65536, GLib.PRIORITY_DEFAULT, cancel, more)

    state["timer"] = GLib.timeout_add(max(1, int(timeout * 1000)), expired)
    stream.read_bytes_async(65536, GLib.PRIORITY_DEFAULT, cancel, more)


def offer_deadline(timeout: float = FOREIGN_READ_SECONDS):
    """(cancellable, stop) for a clipboard/drop ``read_async``: the cancellable is cancelled after
    `timeout` seconds (a peer that never hands over its stream then fails the read instead of leaving
    it pending); call ``stop()`` first thing in the read's callback."""
    from gi.repository import Gio
    cancel = Gio.Cancellable()
    state = {"timer": 0}

    def expired():
        state["timer"] = 0
        cancel.cancel()          # read_finish then fails with a GLib.Error
        return GLib.SOURCE_REMOVE

    def stop():
        if state["timer"]:
            GLib.source_remove(state["timer"])
            state["timer"] = 0
    state["timer"] = GLib.timeout_add(max(1, int(timeout * 1000)), expired)
    return cancel, stop


def read_clipboard_text(widget: Gtk.Widget, limit: int, done, timeout: float = FOREIGN_READ_SECONDS) -> None:
    """The clipboard's text through `read_stream_bounded` (GTK's own paste reads it whole, with no
    limit or deadline): `done(text, None)`, `done(None, "empty")` when it holds no text, else
    `done(None, problem)`."""
    clipboard = widget.get_clipboard()
    mimes = [m for m in TEXT_MIMES if clipboard.get_formats().contain_mime_type(m)]
    if not mimes:
        done(None, "empty")
        return

    def got(cb, result):
        stop()
        try:
            stream, _mime = cb.read_finish(result)
        except GLib.Error as e:
            done(None, e.message or "error")
            return
        read_stream_bounded(stream, limit, lambda data, problem: done(
            None if data is None else data.decode("utf-8", "replace").replace("\x00", ""), problem), timeout)
    cancel, stop = offer_deadline(timeout)   # read_finish fails after the deadline: done(None, …)
    clipboard.read_async(mimes, GLib.PRIORITY_DEFAULT, cancel, got)


def _text_target(widget: Gtk.Widget) -> Gtk.Widget:
    """The widget that really holds the text: an Entry's or SearchEntry's inner Gtk.Text, a TextView."""
    if isinstance(widget, Gtk.Editable) and not isinstance(widget, Gtk.Text):
        return widget.get_delegate() or widget
    return widget


def insert_pasted(target: Gtk.Widget, text: str) -> None:
    """Puts pasted text where the cursor is (over the selection), as GTK's own paste would."""
    if target.get_root() is None:          # the field is gone (a dialog closed meanwhile)
        return
    if isinstance(target, Gtk.TextView):
        buf = target.get_buffer()
        editable = target.get_editable()
        buf.begin_user_action()
        buf.delete_selection(True, editable)
        buf.insert_interactive_at_cursor(text, -1, editable)
        buf.end_user_action()
        target.scroll_mark_onscreen(buf.get_insert())
        return
    if not target.get_editable():
        return
    text = _FIELD_CONTROL.sub(" ", text)   # one line: newlines and other control characters become spaces
    target.delete_selection()
    pos = target.insert_text(text, target.get_position())     # the override returns the new position
    target.set_position(pos if isinstance(pos, int) else -1)


def _bounded_paste(target: Gtk.Widget, limit: int) -> None:
    """Ctrl+V, Shift+Insert and the context menu's Paste all emit "paste-clipboard": GTK's handler
    would read the whole clipboard stream with no limit, so it is replaced by a bounded read."""
    target.stop_emission_by_name("paste-clipboard")

    def done(text, problem):
        if text:
            insert_pasted(target, text)
        elif problem not in (None, "empty") and target.get_root() is not None:
            target.error_bell()
    read_clipboard_text(target, limit, done)


def guard_text_field(widget: Gtk.Widget, max_chars: int | None = None,
                     paste_limit: int = MAX_FIELD_PASTE) -> Gtk.Widget:
    """Every Entry, SearchEntry and TextView goes through here: an optional length cap, a bounded
    paste (`_bounded_paste`) and no drop target of its own (GTK reads a dropped text whole, with no
    limit; a drop on a field is left to the window's bounded drop). Idempotent; returns `widget`."""
    target = _text_target(widget)
    if getattr(target, "_chords_guarded", False):
        return widget
    target._chords_guarded = True
    if max_chars is not None and isinstance(target, Gtk.Text):
        target.set_max_length(max_chars)
    controllers = target.observe_controllers()
    drops = [c for c in (controllers.get_item(i) for i in range(controllers.get_n_items()))
             if isinstance(c, (Gtk.DropTarget, Gtk.DropTargetAsync))]
    for c in drops:
        target.remove_controller(c)
    target.connect("paste-clipboard", _bounded_paste, paste_limit)
    return widget
