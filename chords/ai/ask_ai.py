"""Ask AI runner (port of ``ai/ask_ai.dart`` on top of the vendored ``plugin_ai.py``, API 2).

What Maprisma Chords does itself and this port leaves to ``plugin_ai``:

- Helper discovery (``helper_states``): ``plugin_ai.helpers()`` finds every installed agent of the
  Maprisma helper catalog (Claude Code, Codex, Antigravity, Cursor, Copilot, Grok, Hermes, Oh My Pi,
  OpenClaw, pi; pi's local providers ``pi:<provider>/<model>`` too, but as agents) and the model
  servers: llama-server ``:8080`` (``llama:<model>``), Ollama ``:11434`` (``ollama:<model>``) and LM
  Studio ``:1234`` (``lmstudio:<model>``), loopback only and only when the listening socket belongs to
  this user or a system service. Only llama-server and LM Studio count as "local"
  (``is_local_helper_id``). Ollama does not: its daemon can forward a question to a cloud model, and
  nothing in its chat request can bind the send to a model checked on this PC, so an ``ollama:<model>``
  is its own non-local tier, last in Automatic (``OLLAMA_NOTE``). On top of that, best effort and no promise,
  Chords skips Ollama models Ollama reports as cloud ones (``OLLAMA_CLOUD_NOTE`` in ``helper_states``,
  ``ollama_model_is_local`` before every Ask: ``HelperNotLocal``). Sign-in is recognised per
  helper as in the Dart ``helperStates``. The one to use is chosen in Settings › AI (``ai_helper``;
  '' = Automatic, ``automatic_helper``: the first ready agent, else llama-server / LM Studio, else Ollama;
  a chosen helper that is not ready is
  never replaced by another one: ``HelperUnavailable``).
- Running (``AskRunner``): ``plugin_ai.ask`` builds the argv (no shell, no tools: Claude Code
  ``--tools ""``, Codex read-only without shell/web, pi ``--no-tools`` …), gives the helper a minimal
  environment with only its own key, bounds output and time, talks to local servers over loopback
  HTTP, and records the run and its tokens in the shared plugin AI log. ``web=True`` gives Claude Code
  and Codex web search/fetch only. A local server that is down is started through its systemd user
  unit; models an Ask loaded itself are unloaded by ``AskRunner.release`` (and when Chords quits).
- Dropped from the Dart runner: the bubblewrap jail around Codex (``plugin_ai`` runs it with
  ``--ignore-user-config --ignore-rules`` and its tools switched off instead) and the shared
  ``~/.config/maprisma-ai/settings.json`` helper choice.
- An Ask can be cancelled (``AskRunner.cancel``): the helper's process group is killed, or the HTTP
  request to the local server closed.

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
    "ASK_TIMEOUT", "MAX_ANSWER_BYTES", "PLUGIN", "AskError", "HelperUnavailable", "HelperChanged", "HelperNotLocal",
    "AskRunner", "helper_states", "choose_helper", "can_search_web", "helper_for", "run_in_background",
    "ollama_model_is_local", "is_local_helper_id", "is_ollama_id", "OLLAMA_NOTE", "helper_tier", "helper_ready",
    "automatic_order", "automatic_helper",
]

ASK_TIMEOUT = 240.0
MAX_ANSWER_BYTES = plugin_ai.MAX_ANSWER
PLUGIN = "chords"


class AskError(Exception):
    """A short reason why an Ask did not produce an answer."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


class HelperUnavailable(AskError):
    """The helper chosen in Settings › AI can not answer now. Ask AI then stops: it never switches to
    another helper by itself (a local LLM that is down must not send the question online)."""

    def __init__(self, name: str):
        super().__init__(f"{name} is not available")
        self.unavailable_helper = name


class HelperNotLocal(HelperUnavailable):
    """An ``ollama:<model>`` that Ollama does not show to run on this PC (a cloud model through the
    local daemon, or an answer that does not say): nothing is sent. Shown like ``HelperUnavailable``,
    and the window checks the helpers again (Settings › AI then lists it with ``OLLAMA_CLOUD_NOTE``).
    A best-effort filter: Ollama models are never labelled local anyway (``OLLAMA_NOTE``)."""


class HelperChanged(AskError):
    """The helper Ask AI would use now is not the one the window showed (Automatic, and the helpers
    changed since the window last checked, e.g. an agent signed in while a local LLM was shown as
    "never leaves this computer"). Nothing is sent: the window checks again and the user asks again."""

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
    """The catalog facts of an agent id (``pi:<provider>/<model>`` → pi), None for local models."""
    base = "pi" if helper_id.startswith("pi:") else helper_id
    facts = plugin_ai.HELPERS.get(base)
    if facts is None:
        return None
    return Helper(helper_id, facts.name, facts.login, facts.note, bool(facts.web) and base == helper_id)


def can_search_web(helper_id: str) -> bool:
    """Whether the helper can be given web search/fetch (Claude Code, Codex)."""
    facts = plugin_ai.HELPERS.get(helper_id)
    return bool(facts and facts.web)


LOCAL_SERVER_PREFIXES = ("llama:", "lmstudio:")


def is_local_helper_id(helper_id: str) -> bool:
    """Only a model server Chords talks to itself over loopback that runs every model on this PC
    (llama-server, LM Studio) counts as local. An agent never does, also pi or Hermes with a local
    default model: its config can switch to a cloud model under the same id. Ollama never does either
    (1.4.8): its daemon can forward a question to a cloud model, and its chat request takes a bare model
    name with no local-only switch, so a check before sending can not hold for the send itself."""
    return isinstance(helper_id, str) and helper_id.startswith(LOCAL_SERVER_PREFIXES)


def is_ollama_id(helper_id) -> bool:
    """An ``ollama:`` helper id (its own tier, never local)."""
    return isinstance(helper_id, str) and helper_id.startswith("ollama:")


# --- Automatic: one order for every place that picks or lists helpers ----------------------------------
# Signed-in agents first, then the strictly local servers (llama-server, LM Studio), Ollama last (it can
# forward a question to a cloud model): Automatic only reaches Ollama when no local server is ready.
# helper_states() lists in this order; choose_helper(), ChordsAi._resolve_helper() and the window
# (ui/model.py ai_helper_in_use, ui/ask_ai_page.py) all pick through automatic_helper(), so what the
# window shows is what a question is sent to.

def helper_tier(state) -> int:
    """0 agent, 1 local server (``llama:`` / ``lmstudio:``), 2 Ollama: by the id, whatever the dict says."""
    hid = state.get("id") if isinstance(state, dict) else None
    if is_ollama_id(hid):
        return 2
    return 1 if is_local_helper_id(hid) else 0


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
# a model made FROM one): the question then leaves this PC through the local daemon. Ollama marks them
# with remote_model / remote_host in /api/tags and /api/show. Because a model can change between such a
# check and the chat request (which only names the model), no Ollama model is shown as local (OLLAMA_NOTE).
# Best effort on top: Chords does not ask a model that /api/show does not describe as one on this PC.

OLLAMA_PORT = plugin_ai.LOCAL_PORTS["ollama"]
OLLAMA_SHOW_TIMEOUT = 5.0
OLLAMA_CLOUD_NOTE = "Ollama runs this model in the cloud: Chords does not use it."
OLLAMA_UNCHECKED_NOTE = "Ollama's model list could not be checked: Chords does not use its models now."
OLLAMA_NOTE = "Ollama can forward a question to a cloud model: Chords does not count it as local."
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


def ollama_model_is_local(model: str, *, http: Callable | None = None, cancel=None) -> bool:
    """True only when Ollama's /api/show for exactly this model describes a model on this PC: not a
    cloud name, a 200 answer with its ``details``, and no remote_model / remote_host. Any error, other
    status or odd answer is False. A best-effort filter against cloud models, not a promise that the
    question stays on this PC (Ollama could change the model before the send): no Ollama model is
    labelled local."""
    if not isinstance(model, str) or not model.strip() or ollama_cloud_name(model):
        return False
    try:
        code, data = (http or plugin_ai.local_http)("POST", OLLAMA_PORT, "/api/show", {"model": model},
                                                    timeout=OLLAMA_SHOW_TIMEOUT, cancel=cancel)
    except Exception:  # noqa: BLE001 - could not check: not local
        return False
    if code != 200 or not isinstance(data, dict) or not isinstance(data.get("details"), dict):
        return False
    return not _remote(data) and not _remote(data.get("details"))


def _not_local_state(state: dict, kind: str = "cloud", note: str = OLLAMA_CLOUD_NOTE) -> None:
    """An ``ollama:<model>`` that runs in the cloud (or could not be checked): listed, never ready, never
    "on this PC"."""
    state.update(kind=kind, tokens="plan", ready=False, signed_in=False, local=False, web=False, note=note)


def helper_states(home: str | None = None, env: dict | None = None, probe_local: bool = True) -> list[dict]:
    """Every helper ``plugin_ai`` finds on this PC, as dicts: id, name, kind ("agent"/"local"/"ollama"),
    tokens ("plan"/"free"), ready, note, web, login, verified, plus the Dart ``helperStates`` keys
    installed, signed_in (= ready) and local (no tokens). In ``automatic_order``: agents, then
    llama-server / LM Studio, then Ollama. Local is ``is_local_helper_id`` only: an agent (also
    ``pi:<provider>/<model>``) is kind "agent", an Ollama entry kind "ollama", both with tokens "plan"
    and local False, so the id the window showed also says whether it was shown as local. An Ollama
    model gets ``OLLAMA_NOTE`` instead of plugin_ai's "nothing leaves this PC"; one that runs in the
    cloud (by its name or Ollama's /api/tags) is kind "cloud", never ready, with ``OLLAMA_CLOUD_NOTE``;
    when /api/tags can not be read, every Ollama model is kind "unchecked", not ready
    (``OLLAMA_UNCHECKED_NOTE``)."""
    out = []
    found = plugin_ai.helpers(home=home, env=env, probe_local=probe_local)
    has_ollama = any(h.id.startswith("ollama:") and len(h.id) > len("ollama:") for h in found)
    cloud = ollama_cloud_models() if has_ollama and probe_local else set()
    for h in found:
        state = h.as_dict()
        local = is_local_helper_id(h.id)
        if not local:
            state.update(kind="ollama" if is_ollama_id(h.id) else "agent", tokens="plan")
            # plugin_ai still words pi/Hermes local models as "on this PC"; for Chords they are agents
            note = str(state.get("note") or "").replace("Its model runs on this PC.", "")
            state["note"] = " ".join(re.sub(r"^Local model \(([^)]*)\) through pi\.", r"pi profile (\1).", note).split())
        state.update(installed=True, signed_in=h.ready, local=local)
        model = h.id[len("ollama:"):] if h.id.startswith("ollama:") else None
        if model and (ollama_cloud_name(model) or (cloud is not None and model in cloud)):
            _not_local_state(state)
        elif model and cloud is None:
            _not_local_state(state, "unchecked", OLLAMA_UNCHECKED_NOTE)
        elif model:
            state["note"] = OLLAMA_NOTE          # never plugin_ai's "no tokens, nothing leaves this PC"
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
    ``ollama_check`` (tests): ``ollama_model_is_local``'s signature, asked before every ``ollama:`` Ask.
    """

    def __init__(self, ask: Callable | None = None, timeout: float = ASK_TIMEOUT,
                 clock: Callable[[], float] = time.monotonic, ollama_check: Callable | None = None):
        self._ask = ask or plugin_ai.ask
        self._ollama_check = ollama_check or ollama_model_is_local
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
        """Unloads the local models an Ask loaded itself (not those that were loaded before)."""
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
        sends a local server's request once, also on 503). An ``ollama:<model>`` is only asked when Ollama
        shows that exact model to run on this PC (``ollama_model_is_local``, right before sending); else
        ``HelperNotLocal`` and nothing is sent. That check is best effort, not a "stays local" promise:
        Ollama models are never labelled local (``OLLAMA_NOTE``)."""
        with self.session() as cancel:
            if cancel.is_set():
                raise AskError("cancelled")
            if isinstance(helper_id, str) and helper_id.startswith("ollama:"):
                model = helper_id[len("ollama:"):]
                if not self._ollama_check(model, cancel=cancel):
                    if cancel.is_set():
                        raise AskError("cancelled")
                    raise HelperNotLocal(f"Ollama · {model}")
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
