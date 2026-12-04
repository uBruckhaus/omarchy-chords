"""UI tests for the direct AI Helper selector on the Ask AI page (1.4.10: every send named, no "(Local)")."""
from __future__ import annotations

import asyncio
import os
import unittest
import warnings

from tests.ui_shell.helpers import TempHome, broadway_display, make_services

DISPLAY = broadway_display()

CLAUDE = {"id": "claude", "name": "Claude Code", "kind": "agent", "tokens": "plan", "ready": True}
CODEX = {"id": "codex", "name": "Codex", "kind": "agent", "tokens": "plan", "ready": True}
GEMINI = {"id": "gemini", "name": "Gemini", "kind": "agent", "tokens": "plan", "ready": True}
PI = {"id": "pi", "name": "pi", "kind": "agent", "tokens": "plan", "ready": True}
OLLAMA = {"id": "ollama:qwen3", "name": "Ollama · qwen3", "kind": "local", "tokens": "free", "ready": True}
LLAMA = {"id": "llama:gemma3", "name": "llama.cpp · gemma3", "kind": "local", "tokens": "free", "ready": True}
LMSTUDIO = {"id": "lmstudio:mistral", "name": "LM Studio · mistral", "kind": "local", "tokens": "free", "ready": True}
PI_LOCAL = {"id": "pi:ollama/qwen3", "name": "pi · qwen3", "kind": "local", "tokens": "free", "ready": True}
NOT_READY = {"id": "llama:down", "name": "llama.cpp · down", "kind": "local", "tokens": "free", "ready": False}


def _labels(widget) -> list[str]:
    from gi.repository import Gtk
    out: list[str] = []

    def walk(w):
        if isinstance(w, Gtk.Label):
            out.append(w.get_label())
        c = w.get_first_child()
        while c is not None:
            walk(c)
            c = c.get_next_sibling()
    walk(widget)
    return out


def _dropdown_strings(dd) -> list[str]:
    m = dd.get_model()
    return [m.get_string(i) for i in range(m.get_n_items())] if m is not None else []


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class AskAiHelperSelectorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["CHORDS_OFFSCREEN"] = "1"
        os.environ["CHORDS_NO_ANIMATION"] = "1"
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import GLib, Gtk  # noqa: F401
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            from gi.events import GLibEventLoopPolicy
            asyncio.set_event_loop_policy(GLibEventLoopPolicy())

    @classmethod
    def tearDownClass(cls):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            asyncio.set_event_loop_policy(None)

    def setUp(self):
        self.home_dir = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home_dir.__exit__(None, None, None)

    def run_app(self, check, *, helpers=None, timeout=20):
        from gi.repository import GLib
        from ui.app import ChordsApp
        os.environ["CHORDS_APP_ID"] = f"org.omarchy.chords.test.askai{os.getpid()}"
        services = make_services()
        state = {"helpers": list(helpers or [])}
        services.ai_helper_states = lambda: list(state["helpers"])
        app = ChordsApp(words=[], services=services)
        app._test_helper_state = state
        result = {}

        async def go():
            try:
                for _ in range(10):
                    await asyncio.sleep(0.02)
                r = check(app)
                if asyncio.iscoroutine(r):
                    await r
            except BaseException as e:  # noqa: BLE001
                result["error"] = e
            finally:
                app.window.set_visible(False)
                app.quit()

        def started(*_a):
            GLib.idle_add(lambda: (asyncio.ensure_future(go()), False)[1])
        app.connect("activate", started)
        GLib.timeout_add_seconds(timeout, lambda: (result.setdefault("error", TimeoutError("app hung")), app.quit())[1])
        app.run([])
        if "error" in result:
            raise result["error"]
        return app

    def test_helper_selector_lists_cli_and_local_llms_and_persists(self):
        all_helpers = [CLAUDE, CODEX, GEMINI, PI, OLLAMA, LLAMA, LMSTUDIO, PI_LOCAL, NOT_READY]

        async def check(app):
            # Build Settings first so we can verify live sync between Ask AI and Settings › AI.
            app.home.open("settings")
            await asyncio.sleep(0.05)
            settings_page = app.home.pages["settings"]

            app.home.open("askAi")
            await asyncio.sleep(0.05)
            page = app.home.pages["askAi"]
            dd = page.helper_dropdown

            self.assertEqual(dd.get_name(), "ask-ai-helper-select")
            self.assertEqual(
                dd.values,
                # 1.4.8: Automatic's order (ask_ai.automatic_order): agents (pi:… is one, whatever its
                # dict says), then llama.cpp / LM Studio, Ollama last
                ["", "claude", "codex", "gemini", "pi", "pi:ollama/qwen3", "llama:gemma3", "lmstudio:mistral",
                 "ollama:qwen3"],
            )
            self.assertEqual(
                _dropdown_strings(dd),
                [
                    "Automatic (Claude Code)",
                    "Claude Code",
                    "Codex",
                    "Gemini",
                    "pi",
                    "pi · qwen3",                  # an agent, whatever its state dict says
                    "llama.cpp · gemma3",          # 1.4.10: no helper is labelled "(Local)"
                    "LM Studio · mistral",
                    "Ollama · qwen3",
                ],
            )
            self.assertEqual(dd.get_selected(), 0)
            self.assertIn("Uses the tokens of Claude Code", " ".join(_labels(page.token_hint)))
            warn = ("may pass your question on to other services (for example a cloud model); Chords cannot "
                    "check this.")
            self.assertEqual(page.send_notice.get_label(), f"Ask AI sends to Claude Code. Claude Code {warn}")
            self.assertTrue(page.send_notice.get_visible())

            # Select Ollama -> persists ai_helper, syncs Settings › AI, updates token hint right away.
            # 1.4.8 (review #16363): Ollama can forward a question to a cloud model, so the hint never says
            # "runs on this PC", even with a state dict that claims kind "local" / tokens "free".
            dd.set_selected(dd.values.index("ollama:qwen3"))
            await asyncio.sleep(0.03)
            self.assertEqual(app.services.settings.read()["ai_helper"], "ollama:qwen3")
            self.assertEqual(app.model.ai_helper_in_use["id"], "ollama:qwen3")
            hint_text = " ".join(_labels(page.token_hint))
            self.assertIn("Costs with Ollama · qwen3", hint_text)
            self.assertEqual(page.send_notice.get_label(),
                             f"Ask AI sends to Ollama · qwen3 at 127.0.0.1:11434. Ollama · qwen3 {warn}")
            app.set_setting("ai_enabled", True)
            lib = app.home.pages["library"]
            lib.ask_field.set_text("Wonderwall Oasis")
            lib._field_changed()
            self.assertEqual(lib.ai_hint.get_label(), "Ask AI sends the title to Ollama · qwen3 at 127.0.0.1:11434. "
                                                      f"Enter only searches your library. Ollama · qwen3 {warn}")
            self.assertEqual(settings_page.ai_helper_dd.values[settings_page.ai_helper_dd.get_selected()],
                             "ollama:qwen3")

            # Select llama.cpp and LM Studio -> persist; the destination comes from the id (server, model,
            # loopback address), never from the state's display name; the token hint is about cost only.
            for server_id, expected_name, where in (
                    ("llama:gemma3", "llama.cpp · gemma3", "llama-server · gemma3 at 127.0.0.1:8080"),
                    ("lmstudio:mistral", "LM Studio · mistral", "LM Studio · mistral at 127.0.0.1:1234")):
                dd.set_selected(dd.values.index(server_id))
                await asyncio.sleep(0.03)
                self.assertEqual(app.services.settings.read()["ai_helper"], server_id)
                hint_text = " ".join(_labels(page.token_hint))
                self.assertIn(f"Costs with {expected_name}", hint_text)
                self.assertIn("use no API tokens of an online service", hint_text)
                self.assertEqual(page.send_notice.get_label(),
                                 f"Ask AI sends to {where}. {where.split(' at ')[0]} {warn}")
                # closing the token hint for good keeps the destination and the warning
                app.model.close_token_hint(forever=True)
                await asyncio.sleep(0.03)
                self.assertFalse(page.token_hint.get_visible())
                self.assertTrue(page.send_notice.get_visible())
                self.assertIn(warn, page.send_notice.get_label())
                app.set_setting("ai_token_hint", True)
                app.model.token_hint_closed = False
                app.model.notify_listeners()

            # Switch back to Codex (CLI agent) -> cloud token hint returns immediately.
            dd.set_selected(dd.values.index("codex"))
            await asyncio.sleep(0.03)
            self.assertEqual(app.services.settings.read()["ai_helper"], "codex")
            self.assertIn("Uses the tokens of Codex", " ".join(_labels(page.token_hint)))

            # Switch back to Automatic -> persists empty string.
            dd.set_selected(0)
            await asyncio.sleep(0.03)
            self.assertEqual(app.services.settings.read()["ai_helper"], "")
            self.assertIn("Uses the tokens of Claude Code", " ".join(_labels(page.token_hint)))

        self.run_app(check, helpers=all_helpers)

    def test_helper_selector_disabled_while_busy_and_refresh_reprobes(self):
        from ui.model import ImportJob

        async def check(app):
            app.home.open("askAi")
            await asyncio.sleep(0.05)
            page = app.home.pages["askAi"]
            dd = page.helper_dropdown

            self.assertTrue(dd.get_sensitive())
            self.assertEqual(dd.values, ["", "claude"])

            # Disabled while coach Ask is running.
            app.model.asking_coach = True
            app.model.notify_listeners()
            self.assertTrue(app.model.ai_busy)
            self.assertFalse(dd.get_sensitive())
            app.model.asking_coach = False
            app.model.notify_listeners()
            self.assertFalse(app.model.ai_busy)
            self.assertTrue(dd.get_sensitive())

            # Disabled while song-lookup Ask job is running.
            app.model.job = ImportJob("Take Five", stage="ai")
            app.model.notify_listeners()
            self.assertTrue(app.model.ai_busy)
            self.assertFalse(dd.get_sensitive())
            app.model.job = None
            app.model.notify_listeners()
            self.assertTrue(dd.get_sensitive())

            # Clicking Refresh re-probes helpers and shows newly started local LLMs.
            app._test_helper_state["helpers"] = [CLAUDE, OLLAMA, LLAMA, LMSTUDIO]
            page.helper_refresh_btn.emit("clicked")
            for _ in range(40):
                await asyncio.sleep(0.02)
                if "ollama:qwen3" in dd.values:
                    break
            self.assertEqual(dd.values, ["", "claude", "llama:gemma3", "lmstudio:mistral", "ollama:qwen3"])

        self.run_app(check, helpers=[CLAUDE])

    def test_model_set_setting_and_ai_busy_standalone(self):
        from ui.model import ChordsModel
        services = make_services()
        m = ChordsModel(services)
        m.ai_helpers = [CLAUDE, OLLAMA]
        notified = []
        m.add_listener(lambda: notified.append(m.settings.get("ai_helper")))
        m.set_setting("ai_helper", "ollama:qwen3")
        self.assertEqual(services.settings.read()["ai_helper"], "ollama:qwen3")
        self.assertEqual(m.ai_helper_in_use["id"], "ollama:qwen3")
        self.assertEqual(notified[-1], "ollama:qwen3")
        self.assertFalse(m.ai_busy)
        m.asking_ai = True
        self.assertTrue(m.ai_busy)
        m.asking_ai = False
        self.assertFalse(m.ai_busy)


if __name__ == "__main__":
    unittest.main()
