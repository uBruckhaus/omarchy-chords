"""Chords' settings (~/.config/omarchy/chords/settings.json): port of settings_store.dart. The core
already has it (`chords.settings`, the Dart keys plus `ai_enabled`/`ai_helper`); the window uses
that one, under its Dart file's name."""
from chords.settings import MAX_SETTINGS_BYTES, SETTING_DEFAULTS, SettingsStore  # noqa: F401

__all__ = ["SETTING_DEFAULTS", "SettingsStore", "MAX_SETTINGS_BYTES"]
