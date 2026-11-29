"""Text that goes to or comes from the AI helper (port of ``ai/sanitize.dart``): invisible
characters dropped, one line, bounded; data framed with a per-prompt random tag that untrusted
input cannot close. The frame is a hint to the helper, never a security boundary: every answer is
checked against a closed schema in ``prompts.py`` and applied only after the user's click.
"""

from __future__ import annotations

import re
import secrets

__all__ = ["drop_invisible", "clip_line", "frame_tag", "frame"]

_INVISIBLE = re.compile(
    "[­͏؜ᅟᅠ឴឵᠎​-‏‪-‮⁠-⁤"
    "⁦-⁯ㅤ﻿ﾠ\U000e0000-\U000e007f]"
)
_CONTROLS = re.compile(r"[\x00-\x1f\x7f]+")
_SPACES = re.compile(r"\s{2,}")
_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def drop_invisible(s: str) -> str:
    """Characters a reader cannot see that can carry hidden text (zero width, bidi controls, tags)."""
    return _INVISIBLE.sub("", s)


def clip_line(v, max_chars: int) -> str:
    """``v`` as one line of at most ``max_chars`` characters (no control or invisible characters;
    ``''`` when ``v`` is not a string)."""
    if not isinstance(v, str):
        return ""
    s = _SPACES.sub(" ", _CONTROLS.sub(" ", drop_invisible(v))).strip()
    return s[:max_chars].rstrip() if len(s) > max_chars else s


def frame_tag() -> str:
    """A random tag untrusted data cannot predict in advance."""
    return "data-" + "".join(secrets.choice(_ALPHABET) for _ in range(8))


def frame(text: str, tag: str) -> str:
    """Wraps ``text`` inside ``<tag> ... </tag>``; any occurrence of ``tag`` inside ``text`` is
    neutralized first."""
    return f"<{tag}>\n{text.replace(tag, '[tag]')}\n</{tag}>"
