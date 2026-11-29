"""Opens a link in the user's browser through the XDG desktop portal (D-Bus
org.freedesktop.portal.OpenURI.OpenURI), in-process; `xdg-open` (argv, detached) when there is no
portal. Only http(s) links. Port of open_uri.dart."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

_BAD = re.compile(r"[\x00-\x20\x7f-\x9f\s]")
MAX_URI = 4096


def safe_web_uri(uri) -> str | None:
    if not isinstance(uri, str) or len(uri) > MAX_URI or _BAD.search(uri):
        return None
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    if parts.scheme not in ("https", "http") or not parts.netloc:
        return None
    return uri


def _portal(uri: str) -> bool:
    try:
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                      "org.freedesktop.portal.OpenURI", "OpenURI",
                      GLib.Variant("(ssa{sv})", ("", uri, {})), GLib.VariantType.new("(o)"),
                      Gio.DBusCallFlags.NONE, 10000, None)
        return True
    except Exception:  # noqa: BLE001 - no portal, refused, timed out
        return False


def open_uri_with_portal(uri: str) -> bool:
    """Opens `uri`; False when it is no web link or neither the portal nor xdg-open took it.
    Blocking (up to 10 s): the model runs it on a worker thread."""
    uri = safe_web_uri(uri)
    if uri is None:
        return False
    if _portal(uri):
        return True
    import ui_util
    return ui_util.spawn_detached(["xdg-open", uri])
