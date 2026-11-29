"""The Library's filter drop-downs, group cards and the style / category dialogs
(docs/library-groups.md). Port of library_groups.dart (Maprisma Chords)."""
from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from ui import core_bridge as core  # noqa: E402
from ui.app_look import AppSpace, button, chip, clear, css, flow, flow_add, icon, label  # noqa: E402
from ui.core_bridge import tr, trf  # noqa: E402
from ui.labels import group_label, style_label  # noqa: E402

#: Rows a group card shows before it scrolls on its own.
VISIBLE_ROWS = 8
#: The height of one song row with its gap (a card's own scroll area is 8 of these).
ROW_EXTENT = 78
#: Rows built ahead of a card's own scroll area.
AHEAD_ROWS = 8


def category_color_choices() -> list[tuple[str | None, str]]:
    """The colours a category can have (None: the theme's accent), with their names."""
    return [
        (None, tr("Accent colour")),
        ("#e0a030", tr("Amber")),
        ("#e05a4f", tr("Red")),
        ("#e07ab0", tr("Pink")),
        ("#9a6fe0", tr("Purple")),
        ("#4f86e0", tr("Blue")),
        ("#3fb0bf", tr("Teal")),
        ("#4fae5f", tr("Green")),
        ("#9aa83f", tr("Olive")),
        ("#a5784f", tr("Brown")),
        ("#8a9099", tr("Grey")),
    ]


def song_count_label(n: int) -> str:
    return tr("1 song") if n == 1 else trf("{0} songs", [n])


def group_by_label(by) -> str:
    return {"none": tr("None"), "artist": tr("Artist"), "style": tr("Style"), "category": tr("Category")}[by.value]


class CategoryDot(Gtk.DrawingArea):
    """The coloured dot of a category (its own ``#rrggbb``, else the theme's accent)."""

    def __init__(self, color: str | None, size: int = 10):
        super().__init__()
        self.color = color
        self.set_content_width(size)
        self.set_content_height(size)
        self.set_valign(Gtk.Align.CENTER)
        self.set_halign(Gtk.Align.CENTER)
        self.add_css_class("chords-accent")   # its CSS colour is the accent (for None)
        self.set_draw_func(self._draw)

    def _draw(self, _area, cr, width, height):
        rgba = Gdk.RGBA()
        if not (self.color and rgba.parse(self.color)):
            rgba = self.get_color()
        cr.set_source_rgba(rgba.red, rgba.green, rgba.blue, 1.0)
        r = min(width, height) / 2
        cr.arc(width / 2, height / 2, r, 0, 6.283185307179586)
        cr.fill()


class FilterMenu:
    """A chip-like button that opens a list: "Artist: All". ``items()`` gives ``(value, text, count,
    color)`` rows (count None: no count; color: a category dot, False: none) and None for a
    separator; ``on_selected(value)``. The list is built only when it opens."""

    def __init__(self, icon_name: str, title: str, shown: str, active: bool, items, on_selected,
                 dot: str | None | bool = False):
        mb = Gtk.MenuButton()
        css(mb, "chords-filter")
        if active:
            mb.add_css_class("chords-filter-on")
        box = Gtk.Box(spacing=6)
        box.append(icon(icon_name, 15))
        if dot is not False:
            box.append(CategoryDot(dot, 8))
        self.text = label(trf("{0}: {1}", [title, shown]), ellipsize=True, max_chars=28)
        box.append(self.text)
        box.append(icon("pan-down-symbolic", 12))
        mb.set_child(box)
        mb.set_tooltip_text(title)
        pop = Gtk.Popover()
        pop.set_has_arrow(False)
        mb.set_popover(pop)
        self.items = items
        self.on_selected = on_selected
        self.popover = pop
        self.widget = mb
        pop.connect("show", lambda *_a: self._fill())

    def _fill(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=4, margin_bottom=4, margin_start=4,
                      margin_end=4)
        for item in self.items():
            if item is None:
                box.append(Gtk.Separator())
                continue
            value, text, count, color, checked = item
            b = Gtk.Button()
            b.add_css_class("chords-menu-item")
            row = Gtk.Box(spacing=AppSpace.sm)
            mark = icon("object-select-symbolic", 16)
            mark.set_opacity(1.0 if checked else 0.0)
            row.append(mark)
            if color is not False:
                row.append(CategoryDot(color, 10))
            name = label(text, ellipsize=True, max_chars=32)
            name.set_hexpand(True)
            row.append(name)
            if count is not None:
                row.append(label(str(count), "chords-dim chords-small"))
            b.set_child(row)

            def clicked(_w, v=value):
                self.popover.popdown()
                GLib.idle_add(lambda: (self.on_selected(v), GLib.SOURCE_REMOVE)[1])
            b.connect("clicked", clicked)
            box.append(b)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_propagate_natural_height(True)
        sw.set_propagate_natural_width(True)
        sw.set_max_content_height(420)
        sw.set_min_content_width(220)
        sw.set_child(box)
        self.popover.set_child(sw)


MANAGE = ":manage"


def filter_bar(model, on_manage) -> Gtk.FlowBox:
    """The Library's drop-downs: Artist, Style, Category (each All + the values with song counts)
    and Group by."""
    m = model
    bar = flow(AppSpace.xs)
    facets = m.facets
    artist = next((f for f in facets["artists"] if f.key == m.filter_artist), None)
    style = next((f for f in facets["styles"] if f.key == m.filter_style), None)
    category = m.category_by_id(m.filter_category) if m.filter_category else None

    def artists():
        return [("", tr("All"), None, False, not m.filter_artist)] + [
            (f.key, f.name, f.count, False, f.key == m.filter_artist) for f in facets["artists"]]

    def styles():
        values = sorted(facets["styles"], key=lambda f: style_label(f.name).lower())
        return [("", tr("All"), None, False, not m.filter_style)] + [
            (f.key, style_label(f.name), f.count, False, f.key == m.filter_style) for f in values]

    def categories():
        out = [("", tr("All"), None, False, not m.filter_category)]
        for f in facets["categories"]:
            c = m.category_by_id(f.key)
            out.append((f.key, f.name, f.count, None if c is None else c.color, f.key == m.filter_category))
        out.append(None)
        out.append((MANAGE, tr("Manage categories…"), None, False, False))
        return out

    def pick_category(v):
        if v == MANAGE:
            on_manage()
        else:
            m.set_library_filter(category=v)

    def groups():
        return [(g.value, group_by_label(g), None, False, m.group_by == g) for g in core.LibraryGroupBy]

    menus = [
        FilterMenu("avatar-default-symbolic", tr("Artist"), artist.name if artist else tr("All"), artist is not None,
                   artists, lambda v: m.set_library_filter(artist=v)),
        FilterMenu("audio-x-generic-symbolic", tr("Style"), style_label(style.name) if style else tr("All"),
                   style is not None, styles, lambda v: m.set_library_filter(style=v)),
        FilterMenu("nf:\U000F0316", tr("Category"), category.name if category else tr("All"), category is not None,
                   categories, pick_category, dot=category.color if category else False),
        FilterMenu("view-list-symbolic", tr("Group by"),
                   group_by_label(m.group_by) if m.group_by != core.LibraryGroupBy.none else tr("None"),
                   m.group_by != core.LibraryGroupBy.none, groups, lambda v: m.set_group_by(v)),
    ]
    bar.menus = menus
    for fm in menus:
        flow_add(bar, fm.widget)
    return bar


class GroupCard:
    """One group of songs: a header (name, count, collapse chevron) and its rows. With more than
    VISIBLE_ROWS songs the rows scroll inside the card (built as it scrolls, a few ahead), so the
    page stays short. A collapsed card builds no rows at all; an open one builds them
    when ``build_body`` is called (the page does that lazily, top first)."""

    def __init__(self, page, group, make_row, collapsed: bool):
        self.page = page
        self.group = group
        self.make_row = make_row
        self.collapsed = collapsed
        self.built = False
        self.scroll: Gtk.ScrolledWindow | None = None
        self.rows: Gtk.Box | None = None
        self.rows_built = 0
        self._more_source = 0                 # the idle source building the next rows (0: none)
        self._more_pending = False
        self.disposed = False
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("chords-group-card")
        card.set_overflow(Gtk.Overflow.HIDDEN)
        head = Gtk.Button()
        head.add_css_class("chords-group-head")
        row = Gtk.Box(spacing=AppSpace.sm)
        self.chevron = icon("pan-end-symbolic", 16)
        row.append(self.chevron)
        if group.category is not None:
            row.append(CategoryDot(group.category.color, 10))
        title = label(group_label(group), "chords-strong", ellipsize=True)
        if group.is_none:
            title.add_css_class("chords-dim")
        title.set_hexpand(True)
        row.append(title)
        self.count = label(str(len(group.entries)), "chords-count")
        self.count.set_valign(Gtk.Align.CENTER)
        row.append(self.count)
        head.set_child(row)
        head.connect("clicked", lambda *_a: self.toggle())
        self.head = head
        card.append(head)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm, margin_start=AppSpace.sm,
                            margin_end=AppSpace.sm, margin_bottom=AppSpace.sm)
        card.append(self.body)
        self.widget = card
        self._show_state()

    def _show_state(self):
        self.chevron.set_from_icon_name("pan-end-symbolic" if self.collapsed else "pan-down-symbolic")
        self.head.set_tooltip_text(tr("Show the songs") if self.collapsed else tr("Hide the songs"))
        self.body.set_visible(not self.collapsed)

    def toggle(self) -> None:
        self.set_collapsed(not self.collapsed)
        self.page.model.set_group_collapsed(self.group, self.collapsed)

    def cancel_more(self) -> None:
        """Drops a queued "next rows" build (folded, rebuilt or closed before it ran)."""
        if self._more_source:
            GLib.source_remove(self._more_source)
        self._more_source = 0
        self._more_pending = False

    def dispose(self) -> None:
        """The card leaves the page (list rebuilt, page closed): nothing more is built for it."""
        self.cancel_more()
        self.disposed = True
        self.scroll = self.rows = None

    def set_collapsed(self, collapsed: bool) -> None:
        if self.disposed:
            return
        self.collapsed = collapsed
        if collapsed:
            self.cancel_more()
            clear(self.body)
            self.built = False
            self.scroll = self.rows = None
            self.rows_built = 0
        else:
            self.build_body()
        self._show_state()

    def build_body(self) -> int:
        """Builds the rows of an open card once; returns about how many rows it built."""
        if self.built or self.collapsed or self.disposed:
            return 0
        self.built = True
        entries = self.group.entries
        if len(entries) <= VISIBLE_ROWS:
            for e in entries:
                self.body.append(self.make_row(e))
            self.rows_built = len(entries)
            return len(entries)
        # an own scroll area about 8 rows high: rows are added as it scrolls (a few ahead), so a group
        # of hundreds of songs builds only what can be seen
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm, margin_end=AppSpace.md)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.ALWAYS)
        sw.set_overlay_scrolling(False)                  # a visible scrollbar
        height = VISIBLE_ROWS * ROW_EXTENT
        sw.set_min_content_height(height)
        sw.set_max_content_height(height)
        sw.set_child(rows)
        sw.add_css_class("chords-group-scroll")
        self.scroll, self.rows = sw, rows
        self.body.append(sw)
        self._more(VISIBLE_ROWS + AHEAD_ROWS)
        sw.get_vadjustment().connect("value-changed", lambda *_a: self._scrolled())
        sw.get_vadjustment().connect("changed", lambda *_a: self._scrolled())
        return VISIBLE_ROWS + AHEAD_ROWS

    def _more(self, n: int) -> None:
        entries = self.group.entries
        stop = min(len(entries), self.rows_built + n)
        for e in entries[self.rows_built:stop]:
            self.rows.append(self.make_row(e))
        self.rows_built = stop

    def _scrolled(self) -> None:
        """Near the end of what is built: the next rows."""
        if self.scroll is None or self.rows_built >= len(self.group.entries):
            return
        adj = self.scroll.get_vadjustment()
        if adj.get_page_size() <= 0 or adj.get_upper() <= 0 or self._more_pending:
            return                                        # not laid out yet, or already queued
        if adj.get_value() + adj.get_page_size() >= adj.get_upper() - 2 * ROW_EXTENT:
            self._queue_more()

    def _queue_more(self) -> None:
        """The next rows on the next idle turn (tracked: folding, a rebuilt list or a closed page
        cancels it)."""
        if self._more_pending or self.disposed or self.scroll is None:
            return
        self._more_pending = True
        self._more_source = GLib.idle_add(self._more_idle)

    def _more_idle(self):
        self._more_source = 0
        self._more_pending = False
        if (not self.disposed and not self.collapsed and self.scroll is not None
                and self.widget.get_root() is not None):
            self._more(AHEAD_ROWS * 2)
        return GLib.SOURCE_REMOVE


# --- dialogs ----------------------------------------------------------------------------------------


def style_dialog(home, current: str | None, on_done) -> None:
    """Style…: a built-in style, an own style, or None. ``on_done(style | None)`` (not on Cancel)."""
    from ui.home import Dialog
    from ui.app_look import guard_text_field
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md)
    chips = flow(AppSpace.xs)
    chips.set_max_children_per_line(5)              # wraps: the dialog keeps its width
    body.append(chips)
    chosen = {"key": current if core.is_built_in_style(current) else None}
    buttons: dict = {}
    busy = {"on": False}
    own = Gtk.Entry(text="" if core.is_built_in_style(current) else (current or ""))
    own.set_max_length(core.MAX_STYLE_CHARS)
    guard_text_field(own)

    def show():
        busy["on"] = True
        typed = bool(own.get_text().strip())
        for k, b in buttons.items():
            b.set_active(not typed and chosen["key"] == k)
        busy["on"] = False

    def pick(k):
        if busy["on"]:
            return
        chosen["key"] = k
        busy["on"] = True
        own.set_text("")
        busy["on"] = False
        show()
    for k in [None, *core.BUILT_IN_STYLES]:
        b = chip(tr("None") if k is None else style_label(k), on_toggled=lambda _on, k=k: pick(k))
        buttons[k] = b
        flow_add(chips, b)
    body.append(label(tr("Your own style"), "chords-dim chords-small"))
    body.append(own)
    body.append(label(tr("For example: Bossa nova, Sea shanty, Musical"), "chords-dim chords-tiny", wrap=True))
    own.connect("changed", lambda *_a: None if busy["on"] else show())
    show()
    dialog = None

    def save():
        typed = own.get_text().strip()
        dialog.close()
        on_done(typed if typed else chosen["key"])
    own.connect("activate", lambda *_a: save())
    dialog = Dialog(home, tr("Style"), body, [button(tr("Cancel"), kind="text", on_click=lambda: dialog.cancel()),
                                               button(tr("Save"), kind="filled", on_click=save)], width=520)
    dialog.chips = buttons
    dialog.own = own
    dialog.save = save
    dialog.show()
    return dialog


def categories_dialog(home, model, selected, on_done):
    """Categories…: a check list of the library's categories with "New category…" inline.
    ``on_done(ids)`` with the chosen ids in the categories' order (not on Cancel)."""
    from ui.home import Dialog
    from ui.app_look import guard_text_field
    all_categories = list(model.categories)
    chosen = {cid for cid in selected if any(c.id == cid for c in all_categories)}
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm)
    empty = label(tr("No categories yet. Make the first one below."), "chords-dim chords-small", wrap=True)
    body.append(empty)
    rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    sw = Gtk.ScrolledWindow()
    sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    sw.set_propagate_natural_height(True)
    sw.set_max_content_height(320)
    sw.set_child(rows)
    body.append(sw)
    full_note = label(trf("A song can be in at most {0} categories.", [core.MAX_SONG_CATEGORIES]),
                      "chords-dim chords-small", wrap=True)
    body.append(full_note)
    checks: dict = {}

    def sync():
        full = len(chosen) >= core.MAX_SONG_CATEGORIES
        for cid, cb in checks.items():
            cb.set_sensitive(cid in chosen or not full)
        full_note.set_visible(full)
        empty.set_visible(not all_categories)
        sw.set_visible(bool(all_categories))

    def toggled(cb, cid):
        if cb.get_active():
            chosen.add(cid)
        else:
            chosen.discard(cid)
        sync()

    def add_row(c):
        cb = Gtk.CheckButton(active=c.id in chosen)
        line = Gtk.Box(spacing=AppSpace.sm)
        line.append(CategoryDot(c.color, 10))
        line.append(label(c.name, ellipsize=True, max_chars=36))
        cb.set_child(line)
        cb.connect("toggled", lambda w, cid=c.id: toggled(w, cid))
        checks[c.id] = cb
        rows.append(cb)
    for c in all_categories:
        add_row(c)

    new_line = Gtk.Box(spacing=AppSpace.sm, margin_top=AppSpace.sm)
    name = Gtk.Entry(hexpand=True, placeholder_text=tr("New category…"))
    name.set_max_length(core.MAX_CATEGORY_NAME_CHARS)
    guard_text_field(name)
    new_line.append(name)

    def create():
        n = name.get_text().strip()
        if not n:
            return
        existing = next((c for c in all_categories if c.name.lower() == n.lower()), None)
        c = existing or model.add_category(n)
        if c is None:
            return
        if existing is None:
            all_categories.append(c)
            add_row(c)
        if len(chosen) < core.MAX_SONG_CATEGORIES:
            chosen.add(c.id)
            checks[c.id].set_active(True)
        name.set_text("")
        sync()
    name.connect("activate", lambda *_a: create())
    new_line.append(button(tr("Add"), "list-add-symbolic", kind="outlined", on_click=create))
    body.append(new_line)
    sync()
    dialog = None

    def save():
        dialog.close()
        on_done([c.id for c in all_categories if c.id in chosen])
    dialog = Dialog(home, tr("Categories"), body, [button(tr("Cancel"), kind="text", on_click=lambda: dialog.cancel()),
                                                    button(tr("Save"), kind="filled", on_click=save)], width=440)
    dialog.checks = checks
    dialog.name = name
    dialog.create = create
    dialog.save = save
    dialog.show()
    return dialog


def delete_category_text(songs: int) -> str:
    if songs == 0:
        return tr("No song is in it. This cannot be undone.")
    if songs == 1:
        return tr("1 song loses this category; the song itself stays. This cannot be undone.")
    return trf("{0} songs lose this category; the songs themselves stay. This cannot be undone.", [songs])


def delete_category_dialog(home, c, songs: int, on_yes):
    """Deleting a category asks first, saying how many songs lose it."""
    from ui.home import Dialog
    dialog = None

    def yes():
        dialog.close()
        on_yes()
    delete = button(tr("Delete"), kind="filled", on_click=yes)
    delete.add_css_class("chords-danger-filled")
    dialog = Dialog(home, trf("Delete the category “{0}”?", [c.name]), label(delete_category_text(songs), wrap=True),
                    [button(tr("Cancel"), kind="text", on_click=lambda: dialog.cancel()), delete], width=440)
    dialog.yes = yes
    dialog.show()
    return dialog


def manage_categories_dialog(home, model):
    """Manage categories…: add, rename, colour, reorder and delete the library's categories."""
    from ui.home import Dialog, ask_text
    from ui.app_look import guard_text_field
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md)
    body.append(label(tr("Sort your songs your way: campfire, wedding, to learn… A song can be in several "
                         "categories."), "chords-dim chords-small", wrap=True))
    holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    body.append(holder)
    new_line = Gtk.Box(spacing=AppSpace.sm)
    name = Gtk.Entry(hexpand=True, placeholder_text=tr("New category"))
    name.set_max_length(core.MAX_CATEGORY_NAME_CHARS)
    guard_text_field(name)
    new_line.append(name)
    add = button(tr("Add"), "list-add-symbolic", kind="tonal")
    new_line.append(add)
    body.append(new_line)
    dialog = None

    def do_add():
        n = name.get_text().strip()
        if n and model.add_category(n) is not None:
            name.set_text("")
    add.connect("clicked", lambda *_a: do_add())
    name.connect("activate", lambda *_a: do_add())

    def rename(c):
        ask_text(home, title=tr("Rename category"), label_text=tr("Name"), initial=c.name,
                 on_done=lambda t: model.rename_category(c.id, t) if t.strip() and t.strip() != c.name else None)

    def delete(c):
        delete_category_dialog(home, c, model.category_song_counts().get(c.id, 0), lambda: model.delete_category(c.id))

    def color_menu(c):
        mb = Gtk.MenuButton()
        mb.add_css_class("chords-icon")
        mb.set_child(CategoryDot(c.color, 16))
        mb.set_tooltip_text(tr("Colour"))
        pop = Gtk.Popover()
        pop.set_has_arrow(False)

        def build():
            # the colour list is built when it opens: a dialog with 200 categories builds 200 buttons, not 2 200
            if pop.get_child() is not None:
                return
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=4, margin_bottom=4,
                          margin_start=4, margin_end=4)
            for hex_, text in category_color_choices():
                b = Gtk.Button()
                b.add_css_class("chords-menu-item")
                line = Gtk.Box(spacing=AppSpace.sm)
                mark = icon("object-select-symbolic", 16)
                mark.set_opacity(1.0 if c.color == hex_ else 0.0)
                line.append(mark)
                line.append(CategoryDot(hex_, 14))
                line.append(label(text))
                b.set_child(line)

                def chosen(_w, h=hex_):
                    pop.popdown()
                    GLib.idle_add(lambda: (model.set_category_color(c.id, h), GLib.SOURCE_REMOVE)[1])
                b.connect("clicked", chosen)
                box.append(b)
            pop.set_child(box)
        pop.connect("show", lambda *_a: build())
        mb.set_popover(pop)
        mb.build_colors = build
        return mb

    def signature():
        counts = model.category_song_counts()           # one map from the last scan, not a count per category
        return counts, tuple((c.id, c.name, c.color, counts.get(c.id, 0)) for c in model.categories)

    def fill(counts=None):
        clear(holder)
        if counts is None:
            counts = model.category_song_counts()
        cats = list(model.categories)
        name.set_sensitive(len(cats) < core.MAX_CATEGORIES)
        add.set_sensitive(len(cats) < core.MAX_CATEGORIES)
        if not cats:
            holder.append(label(tr("No categories yet."), "chords-dim", xalign=0.5))
            return
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for i, c in enumerate(cats):
            line = Gtk.Box(spacing=AppSpace.xs)
            line.append(color_menu(c))
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
            words.append(label(c.name, "chords-strong", ellipsize=True))
            words.append(label(song_count_label(counts.get(c.id, 0)), "chords-dim chords-small"))
            line.append(words)
            line.append(button(None, "go-up-symbolic", kind="icon", tooltip=tr("Move up"), sensitive=i > 0,
                               on_click=lambda c=c: model.move_category(c.id, -1)))
            line.append(button(None, "go-down-symbolic", kind="icon", tooltip=tr("Move down"),
                               sensitive=i < len(cats) - 1, on_click=lambda c=c: model.move_category(c.id, 1)))
            line.append(button(None, "document-edit-symbolic", kind="icon", tooltip=tr("Rename…"),
                               on_click=lambda c=c: rename(c)))
            trash = button(None, "user-trash-symbolic", kind="icon", tooltip=tr("Delete"), on_click=lambda c=c: delete(c))
            trash.add_css_class("chords-danger")
            line.append(trash)
            line.category = c
            rows.append(line)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_propagate_natural_height(True)
        sw.set_max_content_height(380)
        sw.set_child(rows)
        holder.append(sw)
        holder.rows = rows

    def changed():
        if dialog is None or dialog.widget.get_parent() is None:
            model.remove_listener(changed)
            return
        counts, sig = signature()
        if sig != getattr(dialog, "_sig", None):
            dialog._sig = sig
            fill(counts)
    dialog = Dialog(home, tr("Categories"), body, [button(tr("Done"), kind="filled", on_click=lambda: dialog.close())],
                    width=540, focus=name)
    counts, dialog._sig = signature()
    fill(counts)
    model.add_listener(changed)
    dialog._changed = changed
    dialog.holder = holder
    dialog.name = name
    dialog.add = do_add
    dialog.rename = rename
    dialog.delete = delete
    dialog.show()
    return dialog
