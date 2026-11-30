"""Where Chords keeps its files (port of paths.dart, with this plugin's roots):

- ``~/.config/omarchy/chords/settings.json`` (app settings)
- ``~/.local/share/omarchy-chords/library/`` (saved song entries, same per-song files as Maprisma Chords)
- ``~/.local/share/omarchy-chords/rhythms/`` (user rhythm presets)
- ``~/Documents/Chords/`` (exports), ``~/Pictures/Chords/`` (F12 shots)
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from chords.files import chmod_path, make_private_folder, user_home, xdg_config_home, xdg_data_home

__all__ = ["ChordsPaths", "rhythms_dir"]


@dataclass(frozen=True)
class ChordsPaths:
    home: str
    config: str
    data: str

    @classmethod
    def from_environment(cls, env=None) -> "ChordsPaths":
        """From the environment (``XDG_*_HOME`` when absolute, else defaults under ``HOME``)."""
        e = os.environ if env is None else env
        return cls(
            home=user_home(e),
            config=os.path.join(xdg_config_home(e), "omarchy", "chords"),
            data=os.path.join(xdg_data_home(e), "omarchy-chords"),
        )

    @property
    def settings_file(self) -> str:
        return os.path.join(self.config, "settings.json")

    @property
    def library_dir(self) -> str:
        return os.path.join(self.data, "library")

    @property
    def trash_dir(self) -> str:
        return os.path.join(self.library_dir, ".trash")

    @property
    def rhythms_dir(self) -> str:
        return os.path.join(self.data, "rhythms")

    @property
    def exports_dir(self) -> str:
        return os.path.join(self.home, "Documents", "Chords")

    @property
    def shots_dir(self) -> str:
        return os.path.join(self.home, "Pictures", "Chords")

    def ensure(self) -> None:
        """Creates the config and library folders privately (0700) when missing."""
        for folder in (self.config, self.data, self.library_dir):
            make_private_folder(folder)
            chmod_path(folder, 0o700)


def rhythms_dir(root=None) -> Path:
    """Returns the private (0700) rhythms folder (``<data>/rhythms`` or ``<root>/rhythms``)."""
    if root is None:
        folder = ChordsPaths.from_environment().rhythms_dir
    else:
        folder = os.path.join(os.fspath(root), "rhythms")
    make_private_folder(folder)
    chmod_path(folder, 0o700)
    return Path(folder)
