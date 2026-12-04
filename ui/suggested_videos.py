"""The card listing real YouTube videos/streams to import alongside AI chord look-ups, with one-click
Import and Open in browser. Port of suggested_videos_card.dart. YouTube is searched only when the user
presses Search YouTube (or Retry / refresh): the title and artist then go to YouTube, online."""
from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from ui.app_look import AppSpace, button, clear, css, icon, label, spinner  # noqa: E402
from ui.core_bridge import tr  # noqa: E402


def search_hint() -> str:
    """What a YouTube search sends, said on its buttons (it is never part of an Ask AI request)."""
    return tr("Searches YouTube online: the song’s title and artist go to YouTube.")


class SuggestedVideosCard:
    def __init__(self, model, query_fallback: str | None = None, for_song_id: str | None = None):
        self.model = model
        self.query_fallback = query_fallback
        self.for_song_id = for_song_id
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs)
        css(self.widget, "chords-card chords-card-pad")
        self.widget.set_name("suggested-videos-card")
        self._sig = None
        self._listening = False
        self._disposed = False
        # Listens to the model only while it is on screen. GTK 4 sends "destroy" only when the last
        # reference goes, and the model's listener list would be that reference: a card the Sheet
        # dropped on a rebuild is unmapped, stops listening and is freed (no leak, no library scans).
        # A weak reference in the signal handlers keeps the widget from holding the card alive.
        import weakref
        ref = weakref.ref(self)
        self.widget.connect("map", lambda *_a: (lambda c: c and c._attach())(ref()))
        self.widget.connect("unmap", lambda *_a: (lambda c: c and c._detach())(ref()))
        self.refresh()

    def _attach(self) -> None:
        if self._listening or self._disposed:
            return
        self._listening = True
        self.model.add_listener(self.refresh)
        self.refresh()

    def _detach(self) -> None:
        if self._listening:
            self._listening = False
            self.model.remove_listener(self.refresh)

    def dispose(self) -> None:
        """Explicit end (AskAiPage.dispose; the Sheet may call it too): no more model updates."""
        self._disposed = True
        self._detach()

    def set_song(self, for_song_id: str | None, query_fallback: str | None = None) -> None:
        self.for_song_id = for_song_id
        self.query_fallback = query_fallback
        self.refresh()

    def _matches(self) -> bool:
        m = self.model
        return m.suggested_videos_for_id is None if self.for_song_id is None else \
            m.suggested_videos_for_id == self.for_song_id

    def _state(self):
        m = self.model
        matches = self._matches()
        videos = list(m.suggested_videos) if matches else []
        searching = matches and m.searching_videos
        error = m.video_search_error if matches else None
        query = ((m.suggested_videos_query if matches else None) or self.query_fallback or "").strip()
        return videos, searching, error, query

    def refresh(self) -> None:
        m = self.model
        videos, searching, error, query = self._state()
        sig = (tuple(v.id for v in videos), searching, error, query, m.busy, m.importing_video_id,
               m.suggested_videos_query is not None and self._matches(),
               tuple(self._in_library(v.url) for v in videos))
        if sig == self._sig:
            return
        self._sig = sig
        box = self.widget
        clear(box)
        head = Gtk.Box(spacing=AppSpace.sm)
        ic = icon("video-x-generic-symbolic", 18)
        ic.add_css_class("chords-accent")
        head.append(ic)
        t = label(tr("Videos & streams to import"), "chords-strong")
        t.set_hexpand(True)
        head.append(t)
        if videos:
            n = label(str(len(videos)), "chords-count chords-count-accent")
            n.set_valign(Gtk.Align.CENTER)
            head.append(n)
        if query:
            if searching:
                head.append(spinner(15))
            else:
                head.append(button(None, "view-refresh-symbolic", kind="icon", tooltip=search_hint(),
                                   on_click=lambda: m.search_videos_for_song(query, for_song_id=self.for_song_id,
                                                                             force=True)))
        box.append(head)
        box.append(label(tr("Import a recording to get the synced timeline, instruments and mute channels."),
                         "chords-dim chords-small", wrap=True))
        if searching and not videos:
            bar = Gtk.ProgressBar()
            bar.add_css_class("chords-progress")
            bar.pulse()
            box.append(bar)
            box.append(label(tr("Searching for videos & streams…"), "chords-dim chords-small"))
        elif error is not None and not videos:
            row = Gtk.Box(spacing=AppSpace.xs)
            e_ic = icon("network-offline-symbolic", 17)
            e_ic.add_css_class("chords-error")
            row.append(e_ic)
            msg = label(error, "chords-error chords-small", wrap=True)
            msg.set_hexpand(True)
            row.append(msg)
            if query:
                row.append(button(tr("Retry"), "view-refresh-symbolic", kind="outlined", tooltip=search_hint(),
                                  on_click=lambda: m.search_videos_for_song(query, for_song_id=self.for_song_id,
                                                                            force=True)))
            box.append(row)
        elif not videos:
            row = Gtk.Box(spacing=AppSpace.sm)
            searched = m.suggested_videos_query is not None and self._matches()
            msg = label(tr("No videos found yet.") if searched or not query else search_hint(),
                        "chords-dim chords-small", wrap=True)
            msg.set_hexpand(True)
            row.append(msg)
            if query:
                search = button(tr("Search YouTube"), "edit-find-symbolic", kind="outlined", tooltip=search_hint(),
                                on_click=lambda: m.search_videos_for_song(query, for_song_id=self.for_song_id,
                                                                          force=True))
                search.set_name("search-youtube")
                row.append(search)
            box.append(row)
        else:
            for i, v in enumerate(videos):
                if i:
                    box.append(Gtk.Separator())
                box.append(self._video_row(v))

    def _in_library(self, url: str) -> bool:
        """From the model's list (read at its last refresh), not a scan of the library folder."""
        fn = getattr(self.model, "in_library", None)
        return fn(url) if callable(fn) else self.model.library.find_by_youtube_url(url) is not None

    def _video_row(self, v) -> Gtk.Widget:
        m = self.model
        existing = True if self._in_library(v.url) else None
        importing = m.importing_video_id == v.id
        row = Gtk.Box(spacing=AppSpace.sm, margin_top=6, margin_bottom=6)
        ic = icon("object-select-symbolic" if existing is not None else "media-playback-start-symbolic", 20)
        ic.add_css_class("chords-good" if existing is not None else "chords-accent")
        row.append(ic)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        words.append(label(v.title, "chords-strong", wrap=True, lines=2, ellipsize=False))
        sub = " · ".join(x for x in (v.channel, v.duration_text) if x)
        if sub:
            words.append(label(sub, "chords-dim chords-tiny", ellipsize=True))
        row.append(words)

        def open_browser():
            async def go():
                if not await m._open_uri(v.url):
                    m.notice(tr("The browser could not be opened."))
            from ui.model import spawn
            spawn(go())
        row.append(button(None, "go-jump-symbolic", kind="icon", tooltip=tr("Open in browser"), on_click=open_browser))
        imp = button(tr("Open") if existing is not None else tr("Import"),
                     "folder-music-symbolic" if existing is not None else "folder-download-symbolic", kind="tonal",
                     on_click=lambda: m.import_suggested_video(v))
        if importing:
            imp.set_child(spinner(14))
        imp.set_sensitive(not (m.busy and existing is None))
        imp.set_valign(Gtk.Align.CENTER)
        row.append(imp)
        return row
