"""Ask AI runner (port of ``ai/ask_ai.dart`` on top of the vendored ``plugin_ai.py``, API 5).

What Maprisma Chords does itself and this port leaves to ``plugin_ai``:

- Helper discovery (``helper_states``): ``plugin_ai.helpers()`` finds every installed agent of the
  Maprisma helper catalog (Claude Code, Codex, Antigravity, Cursor, Copilot, Grok, Hermes, Oh My Pi,
  OpenClaw, pi; pi and Hermes are agents whatever model they are set up with) and the model
  servers: llama-server ``:8080`` (``llama:<model>``), Ollama ``:11434`` (``ollama:<model>``) and LM
  Studio ``:1234`` (``lmstudio:<model>``), loopback only and only when the listening socket belongs to
  this user or a system service. Chords promises nothing about where a question goes (1.4.10): any
  helper may pass it on (an agent to its provider; a loopback listener that answers like llama-server
  may be a proxy to a cloud model; Ollama forwards its cloud models), and Chords cannot check that.
  Every place that sends names the destination first (``helper_destination``: the helper, and a
  model server's address) with ``plugin_ai.FORWARDING_WARNING``. ``is_first_tier_id`` (llama-server,
  LM Studio) and ``is_ollama_id`` only order Automatic. On top of that, best effort and no promise,
  Chords skips Ollama models Ollama reports as cloud ones (``OLLAMA_CLOUD_NOTE`` in ``helper_states``,
  ``ollama_model_not_cloud`` before every Ask: ``OllamaCloudModel``). Sign-in is recognised per
  helper as in the Dart ``helperStates``. The one to use is chosen in Settings › AI (``ai_helper``;
  '' = Automatic, ``automatic_helper``: the first ready agent, else llama-server / LM Studio, else Ollama;
  a chosen helper that is not ready is
  never replaced by another one: ``HelperUnavailable``).
- Running (``AskRunner``): ``plugin_ai.ask`` builds the argv (no shell, no tools: Claude Code
  ``--tools ""``, Codex read-only without shell/web, pi ``--no-tools`` …), gives the helper a minimal
  environment with only its own key, bounds output and time, talks to model servers over loopback
  HTTP, and records the run and its tokens in the shared plugin AI log. ``web=True`` gives Claude Code
  and Codex web search/fetch only. A model server gets exactly one chat request (a schema ask: structured
  output at temperature 0; a server that refuses the schema is an error, never a second request; an
  Ollama ask first reads /api/tags once and skips a model it lists as a cloud one). llama-server that is
  down is started through its systemd user unit, Ollama never is; models an Ask loaded itself are
  unloaded by ``AskRunner.release`` (and when Chords quits).
- Dropped from the Dart runner: the bubblewrap jail around Codex (``plugin_ai`` runs it with
  ``--ignore-user-config --ignore-rules`` and its tools switched off instead) and the shared
  ``~/.config/maprisma-ai/settings.json`` helper choice.
- An Ask can be cancelled (``AskRunner.cancel``): the helper's process group is killed, or the HTTP
  request to the model server closed.

Nothing an agent answers is applied without the user's click. Standard library only; every call
blocks, so the UI runs it on a worker thread (``run_in_background``) and hands the result to its main
loop itself.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import plugin_ai  # noqa: E402  (vendored at the plugin root; never edited here)

__all__ = [
    "ASK_TIMEOUT", "MAX_ANSWER_BYTES", "PLUGIN", "APP_NAME", "AskError", "HelperUnavailable", "HelperChanged",
    "OllamaCloudModel", "AskRunner", "helper_states", "choose_helper", "can_search_web", "helper_for",
    "run_in_background", "ollama_model_not_cloud", "is_first_tier_id", "is_ollama_id", "helper_tier", "helper_ready",
    "automatic_order", "automatic_helper", "helper_destination", "FORWARDING_WARNING",
]

ASK_TIMEOUT = 240.0
MAX_ANSWER_BYTES = plugin_ai.MAX_ANSWER
PLUGIN = "chords"
APP_NAME = "Chords"
# Shown, always, before every send, with helper_destination(): true of every helper (plugin_ai API 3).
FORWARDING_WARNING = plugin_ai.FORWARDING_WARNING


class AskError(Exception):
    """A short reason why an Ask did not produce an answer."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


class HelperUnavailable(AskError):
    """The helper chosen in Settings › AI can not answer now. Ask AI then stops: it never switches to
    another helper by itself (the question goes only where the window said it would)."""

    def __init__(self, name: str):
        super().__init__(f"{name} is not available")
        self.unavailable_helper = name


class OllamaCloudModel(HelperUnavailable):
    """An ``ollama:<model>`` that Ollama's /api/show does not describe as one of its own (a cloud model,
    or an answer that does not say): nothing is sent. Shown like ``HelperUnavailable``, and the window
    checks the helpers again (Settings › AI then lists it with ``OLLAMA_CLOUD_NOTE``). A best-effort
    filter only, never a promise where a question goes (``FORWARDING_WARNING`` is shown for Ollama too)."""


class HelperChanged(AskError):
    """The helper Ask AI would use now is not the one the window showed (Automatic, and the helpers
    changed since the window last checked, e.g. an agent signed in while the window named a model
    server as the destination). Nothing is sent: the window checks again and the user asks again."""

    def __init__(self, name: str):
        super().__init__(f"the AI helper changed to {name}")
        self.changed_helper = name


@dataclass(frozen=True)
class Helper:
    id: str
    name: str
    login: str
    note: str
    web: bool


def helper_for(helper_id: str) -> Helper | None:
    """The catalog facts of an agent id, None for server models (and any other id)."""
    facts = plugin_ai.HELPERS.get(helper_id)
    if facts is None:
        return None
    return Helper(helper_id, facts.name, facts.login, facts.note, bool(facts.web))


def can_search_web(helper_id: str) -> bool:
    """Whether the helper can be given web search/fetch (Claude Code, Codex)."""
    facts = plugin_ai.HELPERS.get(helper_id)
    return bool(facts and facts.web)


FIRST_TIER_PREFIXES = ("llama:", "lmstudio:")


def is_first_tier_id(helper_id: str) -> bool:
    """A llama-server or LM Studio model id (``plugin_ai.is_first_tier``): Automatic's tier after the
    agents, by the id alone. An ordering fact only, never a promise where a question goes (1.4.10): a
    loopback listener that answers like llama-server may pass the question on, so no text depends on
    it."""
    return isinstance(helper_id, str) and helper_id.startswith(FIRST_TIER_PREFIXES)


def is_ollama_id(helper_id) -> bool:
    """An ``ollama:`` helper id (its own tier, last in Automatic)."""
    return isinstance(helper_id, str) and helper_id.startswith("ollama:")


def helper_destination(state, *, address: bool = True, at: str = "{name} at {address}") -> str:
    """Where a send to this helper (an id or a helper state) goes, said before every send: the agent's
    name, or for a model server the server, the model and its loopback address ("llama-server · gemma
    at 127.0.0.1:8080"; ``plugin_ai.destination``, a server's name from its id only). ``at``: the
    interface language's wording with {name} and {address}."""
    return plugin_ai.destination(state, address=address, at=at)


# --- Automatic: one order for every place that picks or lists helpers ----------------------------------
# Signed-in agents first, then llama-server / LM Studio, Ollama last: Automatic only reaches Ollama when
# neither is ready. An order, no promise (every send names its destination and FORWARDING_WARNING).
# helper_states() lists in this order; choose_helper(), ChordsAi._resolve_helper() and the window
# (ui/model.py ai_helper_in_use, ui/ask_ai_page.py) all pick through automatic_helper(), so what the
# window shows is what a question is sent to.

def helper_tier(state) -> int:
    """0 agent, 1 llama-server / LM Studio (``llama:`` / ``lmstudio:``), 2 Ollama: by the id, whatever the dict says."""
    hid = state.get("id") if isinstance(state, dict) else None
    if is_ollama_id(hid):
        return 2
    return 1 if is_first_tier_id(hid) else 0


def helper_ready(state) -> bool:
    """Whether a helper state can answer now (``ready``, else ``signed_in``; missing: no)."""
    return isinstance(state, dict) and state.get("ready", state.get("signed_in")) is True


def automatic_order(states) -> list[dict]:
    """The helper states (dicts with a str id) in Automatic's order; stable within a tier."""
    return sorted((s for s in states or () if isinstance(s, dict) and isinstance(s.get("id"), str)),
                  key=helper_tier)


def automatic_helper(states) -> dict | None:
    """The helper Automatic uses: the first ready one in ``automatic_order``; None when none is ready."""
    return next((s for s in automatic_order(states) if helper_ready(s)), None)


# --- Ollama cloud models ------------------------------------------------------------------------------
# Ollama's daemon on 127.0.0.1:11434 also runs cloud models ("gpt-oss:120b-cloud", "glm-4.6:cloud", or
# a model made FROM one) and forwards a question to ollama.com for them. Ollama marks them with
# remote_model / remote_host in /api/tags and /api/show. Best effort only (a model can change between
# such a check and the chat request, and FORWARDING_WARNING is shown for Ollama like for any helper):
# Chords does not ask a model that Ollama lists as a cloud one.

OLLAMA_PORT = plugin_ai.LOCAL_PORTS["ollama"]
OLLAMA_SHOW_TIMEOUT = 5.0
OLLAMA_CLOUD_NOTE = "Ollama runs this model in the cloud: Chords does not use it."
OLLAMA_UNCHECKED_NOTE = "Ollama's model list could not be checked: Chords does not use its models now."
_CLOUD_NAME = re.compile(r"(?:^|[-_.:/@])cloud(?:[-_.:/@]|$)", re.IGNORECASE)


def _remote(entry) -> bool:
    """A model entry of Ollama that names a remote model or host (remote_model, remote_host …)."""
    return isinstance(entry, dict) and any(str(k).lower().startswith("remote") and v not in (None, "", {}, [])
                                           for k, v in entry.items())


def ollama_cloud_name(model) -> bool:
    """Whether an Ollama model name is a cloud one by its name ("…-cloud", ":cloud" …)."""
    return not isinstance(model, str) or bool(_CLOUD_NAME.search(model))


def ollama_cloud_models(http: Callable | None = None) -> set[str] | None:
    """The names Ollama's model list (/api/tags) marks as remote (remote_* at the top or in its
    ``details``); None when the list can not be read (an error, a status >= 300, no ``models`` list):
    ``helper_states`` then lists no Ollama model as ready."""
    try:
        code, data = (http or plugin_ai.local_http)("GET", OLLAMA_PORT, "/api/tags")
    except Exception:  # noqa: BLE001 - no list: fail closed
        return None
    models = data.get("models") if isinstance(code, int) and code < 300 and isinstance(data, dict) else None
    if not isinstance(models, list):
        return None
    out = set()
    for item in models:
        if _remote(item) or (isinstance(item, dict) and _remote(item.get("details"))):
            out.update(str(item.get(k)).strip() for k in ("name", "model") if isinstance(item.get(k), str))
    return out


def ollama_model_not_cloud(model: str, *, http: Callable | None = None, cancel=None) -> bool:
    """True only when Ollama's /api/show for exactly this model describes one of its own models: not a
    cloud name, a 200 answer with its ``details``, and no remote_model / remote_host. Any error, other
    status or odd answer is False. A best-effort filter against cloud models, never a promise where
    the question goes (Ollama could change the model before the send; FORWARDING_WARNING)."""
    if not isinstance(model, str) or not model.strip() or ollama_cloud_name(model):
        return False
    try:
        code, data = (http or plugin_ai.local_http)("POST", OLLAMA_PORT, "/api/show", {"model": model},
                                                    timeout=OLLAMA_SHOW_TIMEOUT, cancel=cancel)
    except Exception:  # noqa: BLE001 - could not check: not asked
        return False
    if code != 200 or not isinstance(data, dict) or not isinstance(data.get("details"), dict):
        return False
    return not _remote(data) and not _remote(data.get("details"))


def _cloud_state(state: dict, kind: str = "cloud", note: str = OLLAMA_CLOUD_NOTE) -> None:
    """An ``ollama:<model>`` that runs in the cloud (or could not be checked): listed, never ready."""
    state.update(kind=kind, tokens="plan", ready=False, signed_in=False, web=False, note=note)


def helper_states(home: str | None = None, env: dict | None = None, probe_local: bool = True) -> list[dict]:
    """Every helper ``plugin_ai`` finds, as dicts: id, name, kind ("agent"/"local"/"ollama": the id's
    kind), tokens ("plan"/"free": cost only), ready, note, web, login, verified, plus the Dart
    ``helperStates`` keys installed and signed_in (= ready). No "local" key (1.4.10): nothing in a
    state says where a question goes; the window names the destination (``helper_destination``) and
    shows ``FORWARDING_WARNING`` before every send. In ``automatic_order``: agents, then llama-server /
    LM Studio, then Ollama. A server model's note is plugin_ai's (the server, its address and the
    forwarding warning); an Ollama model that runs in the cloud (by its name or Ollama's /api/tags)
    is kind "cloud", never ready, with ``OLLAMA_CLOUD_NOTE``; when /api/tags can not be read, every
    Ollama model is kind "unchecked", not ready (``OLLAMA_UNCHECKED_NOTE``)."""
    out = []
    found = plugin_ai.helpers(home=home, env=env, probe_local=probe_local, app=APP_NAME)
    has_ollama = any(h.id.startswith("ollama:") and len(h.id) > len("ollama:") for h in found)
    cloud = ollama_cloud_models() if has_ollama and probe_local else set()
    for h in found:
        state = h.as_dict()
        state.pop("local", None)                 # an ordering tier in plugin_ai, no fact for the window
        if not is_first_tier_id(h.id):
            state.update(kind="ollama" if is_ollama_id(h.id) else "agent", tokens="plan")
        state.update(installed=True, signed_in=h.ready)
        model = h.id[len("ollama:"):] if h.id.startswith("ollama:") else None
        if model and (ollama_cloud_name(model) or (cloud is not None and model in cloud)):
            _cloud_state(state)
        elif model and cloud is None:
            _cloud_state(state, "unchecked", OLLAMA_UNCHECKED_NOTE)
        out.append(state)
    return automatic_order(out)


def choose_helper(preferred: str = "", states: list[dict] | None = None) -> str | None:
    """The preferred helper when it is ready (None when it is not: no switch to another helper), with
    no preference ``automatic_helper`` over ``states`` (default ``helper_states()``): the first ready
    agent, else llama-server / LM Studio, else Ollama."""
    states = helper_states() if states is None else states
    preferred = (preferred or "").strip()
    if preferred and preferred != "shared":    # the user's choice or nothing: never another helper
        return preferred if any(isinstance(s, dict) and s.get("id") == preferred and helper_ready(s)
                                for s in states) else None
    chosen = automatic_helper(states)
    return chosen["id"] if chosen else None


# A cancel() that arrives while no Ask runs yet (the UI scheduled one on a worker thread that has not
# reached the runner) still stops that Ask when it starts within this many seconds.
CANCEL_GRACE = 2.0


class AskRunner:
    """Runs one Ask at a time through ``plugin_ai.ask``, bounded by time and output.

    Each Ask gets its own cancel event (``session``), so a ``cancel()`` is never lost: one that comes
    while an Ask runs stops it; one that comes just before it starts (within ``CANCEL_GRACE``) stops
    it as soon as it starts; a cancel never reaches a later Ask beyond that.

    ``ask`` (tests): a callable with ``plugin_ai.ask``'s signature used instead of it.
    ``ollama_check`` (tests): ``ollama_model_not_cloud``'s signature, asked before every ``ollama:`` Ask.
    """

    def __init__(self, ask: Callable | None = None, timeout: float = ASK_TIMEOUT,
                 clock: Callable[[], float] = time.monotonic, ollama_check: Callable | None = None):
        self._ask = ask or plugin_ai.ask
        self._ollama_check = ollama_check or ollama_model_not_cloud
        self.timeout = timeout
        self._clock = clock
        self._lock = threading.Lock()
        self._busy = False
        self._owner: int | None = None
        self._cancel: threading.Event | None = None
        self._cancelled_idle_at: float | None = None

    @property
    def busy(self) -> bool:
        return self._busy

    def cancel(self) -> None:
        """Stops the running Ask: its process group is killed or its HTTP request closed. With none
        running yet, the next one that starts within ``CANCEL_GRACE`` is stopped at once."""
        with self._lock:
            if self._cancel is not None:
                self._cancel.set()
            else:
                self._cancelled_idle_at = self._clock()

    def release(self, keep: str | None = None) -> list[str]:
        """Unloads the server models an Ask loaded itself (not those that were loaded before)."""
        return [] if self._busy else plugin_ai.release_local(keep)

    @contextlib.contextmanager
    def session(self):
        """One Ask (with its helper look-up): busy, and its own cancel event (yielded). Nested on the
        same thread (``ChordsAi`` wraps ``run`` in one), the outer session is used."""
        me = threading.get_ident()
        with self._lock:
            if self._busy and self._owner == me and self._cancel is not None:
                event, outer = self._cancel, False
            elif self._busy:
                raise AskError("another Ask is running")
            else:
                event, outer = threading.Event(), True
                pending, self._cancelled_idle_at = self._cancelled_idle_at, None
                if pending is not None and 0 <= self._clock() - pending <= CANCEL_GRACE:
                    event.set()
                self._busy, self._owner, self._cancel = True, me, event
        try:
            yield event
        finally:
            if outer:
                with self._lock:
                    self._busy, self._owner, self._cancel = False, None, None

    def run(self, helper_id: str, prompt: str, schema: dict | None, *, task: str, web: bool = False,
            result_of: Callable[[str], object] | None = None) -> str:
        """The helper's answer text (raises AskError; an error of ``result_of`` is raised as it is).
        One send at most: any failure is an error, never a second or weaker request (``plugin_ai.ask``
        sends a model server's chat request once, also on 503 or a refused schema). An ``ollama:<model>``
        is only asked when Ollama describes that exact model as one of its own (``ollama_model_not_cloud``,
        right before sending); else ``OllamaCloudModel`` and nothing is sent. That check is best effort,
        never a promise where the question goes (``FORWARDING_WARNING``)."""
        with self.session() as cancel:
            if cancel.is_set():
                raise AskError("cancelled")
            if isinstance(helper_id, str) and helper_id.startswith("ollama:"):
                model = helper_id[len("ollama:"):]
                if not self._ollama_check(model, cancel=cancel):
                    if cancel.is_set():
                        raise AskError("cancelled")
                    raise OllamaCloudModel(f"Ollama · {model}")
            answer_errors: list[BaseException] = []

            def checked(answer):  # an answer that does not hold up keeps its own error (FormatError)
                try:
                    return result_of(answer) if result_of is not None else ""
                except Exception as error:
                    answer_errors.append(error)
                    raise

            try:
                return self._ask(helper_id, prompt, schema=schema, plugin=PLUGIN, task=task, timeout=self.timeout,
                                 web=web and can_search_web(helper_id), cancel=cancel, result_of=checked)
            except AskError:
                raise
            except Exception as error:
                if answer_errors and error is answer_errors[-1]:
                    raise
                if cancel.is_set():
                    raise AskError("cancelled") from error
                message = str(error).strip() or type(error).__name__
                raise AskError(message[-400:]) from error


def _release_on_exit() -> None:
    try:
        plugin_ai.release_local()
    except Exception:  # noqa: BLE001 - quitting anyway
        pass


atexit.register(_release_on_exit)


def run_in_background(func: Callable, done: Callable[[object, BaseException | None], None], *args,
                      **kwargs) -> threading.Thread:
    """Runs ``func(*args, **kwargs)`` on a daemon thread and calls ``done(result, error)`` there
    (the UI wraps ``done`` in ``GLib.idle_add`` itself)."""

    def work():
        try:
            result = func(*args, **kwargs)
        except BaseException as error:  # noqa: BLE001 - handed to the caller
            done(None, error)
        else:
            done(result, None)

    thread = threading.Thread(target=work, name="chords-ask-ai", daemon=True)
    thread.start()
    return thread
