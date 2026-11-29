"""What the window uses from the outside: paths, settings, the library, the engine, the AI helper
and the desktop's look. Tests build it with a temporary HOME and fakes. Port of services.dart."""
from __future__ import annotations

import os
import re

from ui import core_bridge as core
from ui.core_bridge import EngineClient, engine_argv
from ui.open_uri import open_uri_with_portal
from ui.settings_store import SettingsStore


def _library_dir(env) -> str:
    paths = getattr(core, "ChordsPaths", None)
    if paths is not None:
        try:
            return paths.from_environment(env).library_dir
        except Exception:  # noqa: BLE001 - fall back to the contract's path
            pass
    return os.path.join(core.xdg_data_home(env), "omarchy-chords", "library")


class _NoAi:
    """Stands in while chords.ai is missing: every question fails with a clear message."""

    shared_helper_id = None

    def cancel(self):
        pass

    def __getattr__(self, name):
        async def fail(*_a, **_k):
            raise RuntimeError("Ask AI is not available in this build.")
        return fail


def _make_ai(env, settings: SettingsStore):
    """chords.ai's ChordsAi over plugin_ai: the helper and the on/off switch are Settings › AI. Automatic
    (never switched) counts as on: ChordsAi then answers "no helper ready" by itself when none is."""
    chords_ai = getattr(core, "ChordsAi", None)
    if chords_ai is None:
        return _NoAi()
    return chords_ai(helper=lambda: settings.read().get("ai_helper") or "",
                     enabled=lambda: settings.read().get("ai_enabled") is not False)


def _helper_states() -> list:
    """The agents and local LLMs chords.ai / plugin_ai find on this PC."""
    from chords.ai import ask_ai
    return ask_ai.helper_states()


class ChordsServices:
    def __init__(self, *, settings, library, engine_factory, ai, read_look, export_dir, open_uri=open_uri_with_portal,
                 environment=None, ai_helper_states=None):
        self.settings = settings
        self.library = library
        # A new engine (started on first use; one per window).
        self.engine_factory = engine_factory
        # Ask AI through plugin_ai (Settings › AI), on by itself while a helper is ready.
        self.ai = ai
        # Lists the installed agents and local LLMs (tests: a fake that finds nothing).
        self.ai_helper_states = ai_helper_states or _helper_states
        self.read_look = read_look
        # Where Export puts the PDF and the .cho: ~/Documents/Chords.
        self.export_dir = export_dir
        # Opens a link in the browser (the desktop portal; tests: a fake).
        self.open_uri = open_uri
        self.environment = environment or {}

    @classmethod
    def start(cls, environment=None):
        env = dict(os.environ if environment is None else environment)
        settings = SettingsStore(SettingsStore.default_file(env))
        library_cls = getattr(core, "SongLibrary")
        from ui import theme
        return cls(
            settings=settings,
            library=library_cls(_library_dir(env)),
            engine_factory=lambda: EngineClient(engine_argv()),
            ai=_make_ai(env, settings),
            read_look=theme.read_desktop_look,
            export_dir=cls.default_export_dir(env),
            environment=env,
        )

    @staticmethod
    def default_export_dir(env) -> str:
        """XDG_DOCUMENTS_DIR from user-dirs.dirs, else ~/Documents; plus "Chords"."""
        home = core.user_home(env)
        docs = os.path.join(home, "Documents")
        try:
            data = core.read_regular_bytes(os.path.join(core.xdg_config_home(env), "user-dirs.dirs"), 64 * 1024,
                                           follow=True)
            if data:
                m = re.search(r'^XDG_DOCUMENTS_DIR="(.*)"$', data.decode("utf-8", "replace"), re.M)
                if m:
                    v = m.group(1).replace("$HOME", home)
                    if os.path.isabs(v) and v != home:
                        docs = v
        except Exception:  # noqa: BLE001 - ~/Documents
            pass
        return os.path.join(docs, "Chords")
