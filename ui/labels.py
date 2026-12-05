"""Words for things: chord and key names in the chosen note names, sources, sizes, durations,
errors. Port of labels.dart. Icons are names for `ui.app_look.icon()`: an Adwaita symbolic icon,
or `nf:<glyph>` for a Nerd Font glyph (the house's sparkle and gear)."""
from __future__ import annotations

from ui import core_bridge as core
from ui.core_bridge import EngineError, tr, trf

SPARKLE = "nf:\U000F0674"   # md-creation, Ask AI's sparkle in the family
GEAR = "nf:\U000F0493"      # md-cog


def chord_name(c, naming) -> str:
    """`c` in Settings › Note names (letters, Do Re Mi, German H)."""
    return c.spell(naming=naming)


def key_name(key, naming) -> str:
    """A key like "G" or "Em" in the chosen note names; '' when unknown."""
    return key.spell(naming=naming) if key is not None else ""


def _kind(k) -> str:
    return getattr(k, "name", None) or str(k)


def source_icon(k) -> str:
    return {
        "youtube": "video-x-generic-symbolic",
        "file": "audio-x-generic-symbolic",
        "paste": "edit-paste-symbolic",
        "ai": SPARKLE,
        "capture": "audio-speakers-symbolic",
    }.get(_kind(k), "audio-x-generic-symbolic")


def source_label(k) -> str:
    kind = _kind(k)
    if kind == "youtube":
        return tr("YouTube")
    if kind == "file":
        return tr("Audio file")
    if kind == "paste":
        return tr("Pasted")
    if kind == "ai":
        return tr("Ask AI")
    return tr("Recorded")


def _fixed(v: float, digits: int) -> str:
    return f"{v:.{digits}f}"


def size_label(n: int) -> str:
    if n < 1024:
        return trf("{0} B", [n])
    if n < 1024 * 1024:
        return trf("{0} KB", [_fixed(n / 1024, 0)])
    if n < 1024 * 1024 * 1024:
        return trf("{0} MB", [_fixed(n / 1024 / 1024, 1)])
    return trf("{0} GB", [_fixed(n / 1024 / 1024 / 1024, 2)])


def duration_label(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


def stage_label(stage: str) -> str:
    return {
        "download": tr("Downloading…"),
        "decode": tr("Decoding…"),
        "analyse": tr("Finding the chords…"),
        "melody": tr("Finding the solo…"),
        "band": tr("Finding the instruments…"),
        "ai": tr("Asking the AI…"),
        "capture": tr("Listening…"),
    }.get(stage, tr("Working…"))


def error_text(e) -> str:
    """An engine, library or AI error in words."""
    code = getattr(e, "code", None)
    message = getattr(e, "message", "") or ""
    if isinstance(e, EngineError) or (code and type(e).__name__ == "EngineError"):
        if code == "unsupported_format":
            return tr("This audio format can’t be read. Try WAV, FLAC, MP3, OGG or M4A.")
        if code == "youtube_unavailable":
            return tr("YouTube doesn’t give out this video’s audio.")
        if code == "network":
            return tr("The network is not reachable.") if not message else trf("The network is not reachable: {0}", [message])
        if code == "bad_request":
            return tr("This link or file could not be imported.") if not message else trf("Could not import: {0}", [message])
        if code == "too_long":
            return tr("The song is longer than your maximum import length. You can increase it in Settings.")
        if code == "no_audio_device":
            return tr("No sound device was found.")
        if code == "nothing_captured":
            return tr("Hardly anything was recorded. Start the song, then press Listen.")
        if code == "spawn_failed":
            return tr("The audio engine could not be started.")
        if code in ("process_exited", "disposed"):
            return tr("The audio engine stopped.")
        if code == "timeout":
            return tr("The audio engine did not answer in time.")
        return trf("The audio engine failed: {0}", [message or code])
    ask_error = getattr(core, "AskError", None)
    if ask_error is not None and isinstance(e, ask_error):
        if getattr(e, "changed_helper", None):
            return trf("The AI helper changed to {0}. Ask again to use it.", [e.changed_helper])
        if getattr(e, "unavailable_helper", None):
            return trf("{0} is not available. Start it or choose another helper in Settings › AI.",
                       [e.unavailable_helper])
        if "no signed-in" in message or "no agent" in message or "off" == code:
            return tr("No AI helper is ready. Turn on Ask AI and choose an agent in Settings › AI.")
        return trf("The AI failed: {0}", [message])
    library_error = getattr(core, "LibraryError", None)
    if library_error is not None and isinstance(e, library_error):
        if code == "category_not_found":
            return tr("This category no longer exists. It may have been deleted elsewhere.")
        if code == "not_found" and message.startswith("Library entry not found"):
            # a song deleted from outside (chords-core, Maprisma Chords) while its row was shown
            return tr("This song is no longer in the library. It may have been deleted elsewhere.")
        if code == "category_exists":
            return tr("There is a category with this name already.")
        if code == "invalid_category_name":
            return tr("A category name has 1 to 40 characters.")
        if code == "too_many_categories":
            return tr("That is more categories than a library or song can have.")
        if code == "invalid_style":
            return tr("A style has 1 to 40 characters.")
        return message or str(e)
    if type(e).__name__ in ("FormatError", "FormatException", "JSONDecodeError"):
        return tr("The AI’s answer could not be used.")
    return str(e)


def style_label(style) -> str:
    """A song's style as shown: a built-in key translated, an own text as it is ('' for none)."""
    if not style:
        return ""
    names = getattr(core, "BUILT_IN_STYLE_NAMES", {})
    if style not in names:
        return str(style)
    return tr("Children’s songs") if style == "children" else tr(names[style])


def group_label(group) -> str:
    """A Library group card's name: the artist, the style (translated), the category; "No …" for the rest."""
    by = getattr(getattr(group, "by", None), "value", "")
    if group.is_none:
        return {"artist": tr("No artist"), "style": tr("No style"), "category": tr("No category")}.get(by, "")
    return style_label(group.name) if by == "style" else group.name


def mic_button_texts() -> list[str]:
    """The mic button's own texts, listed so the translations check sees them."""
    return [tr("Dictate"), tr("Stop and insert"), tr("Listening…"), trf("Dictation is not available: {0}", [""])]


# --- AI helper notes (plugin_ai, English) -----------------------------------------------------------------
# plugin_ai builds a helper's note from these sentences (agents' own notes, then what is missing);
# helper_note() translates it sentence by sentence. A sentence that matches none stays as it is.
HELPER_NOTES = (
    "No tools: it only reads the question.",
    "Read-only sandbox without shell, web, MCP or your Codex settings.",
    "Plan mode in its sandbox.",
    "Ask mode in its sandbox.",
    "Shell, file reads and writes, web, memory and its GitHub MCP server denied.",
    "Read-only sandbox.",
    "In-memory task list only: no files, terminal, web or MCP.",
    "No tools or extensions.",
    "Every tool denied.",
    "No tools, MCP servers, extensions or project files.",
    "Ollama runs this model in the cloud: Chords does not use it.",
    "Ollama's model list could not be checked: Chords does not use its models now.",
    "Not tried with Ask AI yet.",
    "Not signed in.",
)
HELPER_NOTE_TEMPLATES = (
    "Not signed in: run `{0}` in a terminal.",
    "Port {0} belongs to another user's program: not used.",
    "{0} is installed but not running.",
    "{0} is running without a chat model.",
    "{0} is not running.",
    "{0} at {1}.",
    "{0} may pass your question on to other services (for example a cloud model); {1} cannot check this.",
)


def _template_re(t: str):
    import re
    parts = re.split(r"(\{\d\})", t)
    return re.compile("^" + "".join("(.+?)" if re.fullmatch(r"\{\d\}", p) else re.escape(p) for p in parts) + "$")


_NOTE_PATTERNS: list = []


def helper_is_ollama(h) -> bool:
    """An ``ollama:`` helper (its own cost wording in the token hint)."""
    return isinstance(h, dict) and core.is_ollama_id(h.get("id"))


def helper_is_first_tier(h) -> bool:
    """A llama-server / LM Studio helper, by its id (its own cost wording in the token hint only: never
    a statement where a question goes, 1.4.10)."""
    return isinstance(h, dict) and core.is_first_tier_id(h.get("id"))


# --- where a send goes (1.4.10: every send names it first, with the forwarding warning) -------------------
FORWARDING_WARNING = ("{0} may pass your question on to other services (for example a cloud model); "
                      "{1} cannot check this.")


def helper_destination(h) -> str:
    """Where a send to this helper goes, in the interface language: the agent's name, or for a model
    server the server, the model and its loopback address ("llama-server · gemma at 127.0.0.1:8080").
    The server's name comes from its id (``plugin_ai.destination``), never from a display name."""
    if not isinstance(h, dict) or not isinstance(h.get("id"), str):
        return ""
    return core.helper_destination(h, at=trf("{0} at {1}", ["{name}", "{address}"]))


def helper_forwarding(h) -> str:
    """The forwarding warning for this helper (always shown before a send, never closable)."""
    if not isinstance(h, dict) or not isinstance(h.get("id"), str):
        return ""
    return trf(FORWARDING_WARNING, [core.helper_destination(h, address=False), "Chords"])


def send_notice(h, missing: str | None = None) -> str:
    """The line every place that sends shows before the click: "Ask AI sends to <destination>." plus
    the forwarding warning; the chosen helper that is not ready; '' when there is no helper."""
    if missing:
        return trf("{0} is not available. Start it or choose another helper in Settings › AI.", [missing])
    if not isinstance(h, dict) or not isinstance(h.get("id"), str):
        return ""
    return f"{trf('Ask AI sends to {0}.', [helper_destination(h)])} {helper_forwarding(h)}"


# --- what a send carries from the open song (1.4.14, #16363 Medium) --------------------------------------
SONG_FIELD_LABELS = {"title": "title", "artist": "artist", "instruments": "instruments", "key": "key",
                     "capo": "capo", "tempo": "tempo", "chords": "chords"}
SONG_CONTEXT_NOTICE = "Sent along from the open song: {0}."
SHEET_AI_SENDS = ("These buttons send the song's chords, key and tempo (tips also the capo; the check also "
                  "when each chord is played), but not its title or artist.")


def song_context_notice(fields) -> str:
    """The coach's send notice addition: which details of the open song go along with the question
    ('' when none do). ``fields`` are ChordsModel.COACH_CONTEXT_FIELDS names; unknown names are skipped."""
    names = [tr(SONG_FIELD_LABELS[f]) for f in (fields or ()) if f in SONG_FIELD_LABELS]
    return trf(SONG_CONTEXT_NOTICE, [", ".join(names)]) if names else ""


def helper_note(note: str) -> str:
    """A plugin_ai helper note in the interface language (plain text, at most 300 characters)."""
    import re
    if not isinstance(note, str) or not note.strip():
        return ""
    if not _NOTE_PATTERNS:
        _NOTE_PATTERNS.extend((t, _template_re(t)) for t in HELPER_NOTE_TEMPLATES)
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", note.strip()[:600]):
        if sentence in HELPER_NOTES:
            out.append(tr(sentence))
            continue
        for template, pattern in _NOTE_PATTERNS:
            m = pattern.match(sentence)
            if m:
                out.append(trf(template, list(m.groups())))
                break
        else:
            out.append(sentence)
    return " ".join(out)[:300]
