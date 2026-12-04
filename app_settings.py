"""
app_settings.py — Small persisted app preferences (JSON in %APPDATA%).

Kept separate from the learned user profile: these are choices the user makes,
not measurements. Unknown keys are ignored and missing keys fall back to
DEFAULTS, so the file can grow without migrations.
"""

import json
import logging
import os

logger = logging.getLogger("AdaptiveUI.Settings")

DEFAULTS = {
    "play_intro": True,  # play the intro animation when the app opens
}


def settings_path():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "AdaptiveUIEngine", "settings.json")


def load(path=None):
    path = path or settings_path()
    settings = dict(DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8") as f:
            stored = json.load(f)
        if isinstance(stored, dict):
            for key, default in DEFAULTS.items():
                if key in stored and isinstance(stored[key], type(default)):
                    settings[key] = stored[key]
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("Settings unreadable (%s); using defaults.", e)
    return settings


def save(settings, path=None):
    path = path or settings_path()
    clean = {k: settings.get(k, v) for k, v in DEFAULTS.items()}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(clean, f, indent=2)
        os.replace(tmp, path)
        return True
    except Exception as e:
        logger.warning("Failed to save settings: %s", e)
        return False


def update(key, value, path=None):
    """Set one known setting (type-checked) and persist. Returns the new settings."""
    if key not in DEFAULTS or not isinstance(value, type(DEFAULTS[key])):
        raise ValueError(f"invalid setting {key!r}={value!r}")
    settings = load(path)
    settings[key] = value
    save(settings, path)
    return settings
