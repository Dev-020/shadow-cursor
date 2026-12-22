"""
The settings store (#056, #067): persistent settings file for Shadow Cursor.

Standard library only and no `src` imports: `src/main.py` runs `load()` and `apply_to_environ()`
before anything imports `src.config` (which loads `.env` and evaluates SHADOW_CURSOR_* variables).

Precedence of one setting: its launch flag (`--set`), then the process environment, then
settings.json (`apply_to_environ`), then `.env` (`dotenv.load_dotenv`), then the hardcoded default.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from typing import Any, Optional

FILE_VERSION = 1
MAX_RECENT = 10


def settings_path(environ: Mapping[str, str] = os.environ) -> str:
    r"""The default path to settings.json: `%LOCALAPPDATA%\ShadowCursor\settings.json`."""
    return os.path.join(environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ShadowCursor", "settings.json")


@dataclass(frozen=True)
class Setting:
    """Metadata and validation rules for one setting in the registry."""

    name: str
    kind: str  # "text", "choice", "flag", "seconds", "fraction"
    choices: tuple[str, ...] = ()
    low: float | int | None = None
    high: float | int | None = None
    label: str = ""
    group: str = ""  # "agents", "middleman", "ui"
    applies: str = ""  # "now", "next_session", "restart"


SETTINGS: tuple[Setting, ...] = (
    Setting(
        name="SHADOW_CURSOR_ORCHESTRATOR_ENGINE",
        kind="choice",
        choices=("claude", "agy"),
        label="Orchestrator engine",
        group="agents",
        applies="restart",
    ),
    Setting(
        name="SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL",
        kind="text",
        label="Orchestrator Claude model",
        group="agents",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_EFFORT",
        kind="text",
        label="Orchestrator Claude effort",
        group="agents",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_ORCHESTRATOR_AGY_MODEL",
        kind="text",
        label="Orchestrator AGY model",
        group="agents",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_WORKER_CLAUDE_MODEL",
        kind="text",
        label="Worker Claude model",
        group="agents",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_WORKER_CLAUDE_EFFORT",
        kind="text",
        label="Worker Claude effort",
        group="agents",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_WORKER_AGY_MODEL",
        kind="text",
        label="Worker AGY model",
        group="agents",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_MIDDLEMAN_ENGINE",
        kind="choice",
        choices=("claude", "agy", "pi"),
        label="Middle-man engine",
        group="middleman",
        applies="restart",
    ),
    Setting(
        name="SHADOW_CURSOR_MIDDLEMAN_CLAUDE_MODEL",
        kind="text",
        label="Middle-man Claude model",
        group="middleman",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_MIDDLEMAN_CLAUDE_EFFORT",
        kind="text",
        label="Middle-man Claude effort",
        group="middleman",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL",
        kind="text",
        label="Middle-man AGY model",
        group="middleman",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_MIDDLEMAN_PI_MODEL",
        kind="text",
        label="Middle-man Pi model",
        group="middleman",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_MIDDLEMAN_PI_THINKING",
        kind="text",
        label="Middle-man Pi thinking",
        group="middleman",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_MIDDLEMAN_ENABLED",
        kind="flag",
        label="Middle-man enabled",
        group="middleman",
        applies="restart",
    ),
    Setting(
        name="SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER",
        kind="flag",
        label="Middle-man auto deeper",
        group="middleman",
        applies="now",
    ),
    Setting(
        name="SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA",
        kind="flag",
        label="Middle-man look requires camera",
        group="middleman",
        applies="now",
    ),
    Setting(
        name="SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC",
        kind="seconds",
        low=60.0,
        high=86400.0,
        label="Middle-man idle stop (seconds)",
        group="middleman",
        applies="now",
    ),
    Setting(
        name="SHADOW_CURSOR_HERMES_MODEL",
        kind="text",
        label="Hermes model",
        group="agents",
        applies="restart",
    ),
    Setting(
        name="SHADOW_CURSOR_HERMES_REASONING",
        kind="text",
        label="Hermes reasoning",
        group="agents",
        applies="restart",
    ),
    Setting(
        name="SHADOW_CURSOR_PI_MODEL",
        kind="text",
        label="Pi model",
        group="agents",
        applies="restart",
    ),
    Setting(
        name="SHADOW_CURSOR_PI_EFFORT",
        kind="text",
        label="Pi effort",
        group="agents",
        applies="restart",
    ),
    Setting(
        name="SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL",
        kind="text",
        label="Frontline Claude model",
        group="agents",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT",
        kind="text",
        label="Frontline Claude effort",
        group="agents",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_FRONTLINE_AGY_MODEL",
        kind="text",
        label="Frontline AGY model",
        group="agents",
        applies="next_session",
    ),
    Setting(
        name="SHADOW_CURSOR_RESPONSE_HOLD_SEC",
        kind="seconds",
        low=1.0,
        high=600.0,
        label="Response card hold seconds",
        group="ui",
        applies="now",
    ),
    Setting(
        name="SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC",
        kind="seconds",
        low=1.0,
        high=120.0,
        label="HUD rolls up after (seconds)",
        group="ui",
        applies="now",
    ),
    Setting(
        name="SHADOW_CURSOR_HUD_FADE_AFTER_SEC",
        kind="seconds",
        low=0.5,
        high=60.0,
        label="HUD fades after (seconds)",
        group="ui",
        applies="now",
    ),
    Setting(
        name="SHADOW_CURSOR_HUD_WAKE_HOVER_SEC",
        kind="seconds",
        low=0.1,
        high=5.0,
        label="HUD wake hover (seconds)",
        group="ui",
        applies="now",
    ),
    Setting(
        name="SHADOW_CURSOR_HUD_ANSWER_HOLD_SEC",
        kind="seconds",
        low=1.0,
        high=120.0,
        label="HUD answer hold (seconds)",
        group="ui",
        applies="now",
    ),
    Setting(
        name="SHADOW_CURSOR_HUD_BAR_OPACITY",
        kind="fraction",
        low=0.3,
        high=1.0,
        label="HUD bar opacity",
        group="ui",
        applies="now",
    ),
    Setting(
        name="SHADOW_CURSOR_HUD_PANEL_OPACITY",
        kind="fraction",
        low=0.3,
        high=1.0,
        label="HUD panel opacity",
        group="ui",
        applies="now",
    ),
    Setting(
        name="SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC",
        kind="seconds",
        low=1.0,
        high=600.0,
        label="Response card error hold (seconds)",
        group="ui",
        applies="now",
    ),
)

_SETTINGS_BY_NAME: dict[str, Setting] = {s.name: s for s in SETTINGS}


def setting(name: str) -> Setting | None:
    """Look up a setting in the registry by its environment variable name."""
    return _SETTINGS_BY_NAME.get(name)


@dataclass(frozen=True)
class TrustedEntry:
    """One trusted repository path entry."""

    path: str
    trusted_at: str
    verify: str | None


@dataclass(frozen=True)
class LoadedSettings:
    """The result of loading settings.json."""

    values: dict[str, str]
    target_current: str | None
    target_recent: tuple[str, ...]
    trusted: tuple[TrustedEntry, ...]
    extra: dict[str, Any]
    problems: tuple[str, ...]


def check_value(setting: Setting, raw: Any) -> tuple[str | None, str | None]:
    """Check a raw JSON value against a setting definition.

    Returns (environment_text, None) on success, or (None, problem_description) on failure.
    Every problem description names the setting and why it failed.
    """
    if setting.kind == "text":
        if not isinstance(raw, str):
            return None, f"{setting.name}: text value must be a JSON string, got {type(raw).__name__}"
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
            return None, f"{setting.name}: text value must not contain control characters"
        stripped = raw.strip()
        if not (1 <= len(stripped) <= 200):
            return (
                None,
                f"{setting.name}: text length after strip must be between 1 and 200 characters, got {len(stripped)}",
            )
        return stripped, None

    if setting.kind == "choice":
        if not isinstance(raw, str):
            return None, f"{setting.name}: choice value must be a JSON string, got {type(raw).__name__}"
        lowered = raw.strip().lower()
        if lowered not in setting.choices:
            return None, f"{setting.name}: choice must be one of {setting.choices}, got {raw!r}"
        return lowered, None

    if setting.kind == "flag":
        if not isinstance(raw, bool):
            return None, f"{setting.name}: flag value must be a JSON boolean, got {raw!r}"
        return ("1" if raw else "0"), None

    if setting.kind in ("seconds", "fraction"):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None, f"{setting.name}: {setting.kind} value must be a JSON number, got {raw!r}"
        if not math.isfinite(raw):
            return None, f"{setting.name}: {setting.kind} value must be finite, got {raw!r}"
        val = float(raw)
        low = setting.low if setting.low is not None else float("-inf")
        high = setting.high if setting.high is not None else float("inf")
        if not (low <= val <= high):
            return None, f"{setting.name}: {setting.kind} value must be between {setting.low} and {setting.high}, got {val}"
        return repr(val), None

    return None, f"{setting.name}: unknown setting kind {setting.kind!r}"


def to_json_value(setting: Setting, env_text: str | Any) -> Any:
    """Convert an environment variable text representation back to its JSON type."""
    if setting.kind == "flag":
        if isinstance(env_text, bool):
            return env_text
        return str(env_text).strip().lower() in ("1", "true", "yes", "on")

    if setting.kind in ("seconds", "fraction"):
        if isinstance(env_text, (int, float)) and not isinstance(env_text, bool):
            return float(env_text)
        return float(env_text)

    if setting.kind == "choice":
        return str(env_text).strip().lower()

    if setting.kind == "text":
        return str(env_text).strip()

    return env_text


def load(path: str) -> LoadedSettings:
    """Load settings from the given JSON file path. Never raises an exception."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        return LoadedSettings(
            values={},
            target_current=None,
            target_recent=(),
            trusted=(),
            extra={},
            problems=(),
        )
    except OSError as err:
        return LoadedSettings(
            values={},
            target_current=None,
            target_recent=(),
            trusted=(),
            extra={},
            problems=(f"could not read settings file {path}: {err}",),
        )

    try:
        doc = json.loads(content)
    except json.JSONDecodeError as err:
        return LoadedSettings(
            values={},
            target_current=None,
            target_recent=(),
            trusted=(),
            extra={},
            problems=(f"malformed JSON in settings file {path}: {err}",),
        )

    if not isinstance(doc, dict):
        return LoadedSettings(
            values={},
            target_current=None,
            target_recent=(),
            trusted=(),
            extra={},
            problems=(f"settings file {path} top-level must be a JSON object, got {type(doc).__name__}",),
        )

    version = doc.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version != FILE_VERSION:
        return LoadedSettings(
            values={},
            target_current=None,
            target_recent=(),
            trusted=(),
            extra={},
            problems=(
                f"settings file {path} has version {version!r} (expected {FILE_VERSION}): "
                "from a newer build and was ignored",
            ),
        )

    problems: list[str] = []
    values: dict[str, str] = {}

    if "settings" in doc:
        raw_settings = doc["settings"]
        if not isinstance(raw_settings, dict):
            problems.append(
                f"settings section in {path} must be a JSON object, got {type(raw_settings).__name__}"
            )
        else:
            for key, raw_val in raw_settings.items():
                s = setting(key)
                if s is None:
                    problems.append(f"unknown setting {key!r} in {path}")
                else:
                    env_text, prob = check_value(s, raw_val)
                    if prob is not None:
                        problems.append(prob)
                    elif env_text is not None:
                        values[key] = env_text

    target_current: str | None = None
    target_recent: tuple[str, ...] = ()

    if "target" in doc:
        raw_target = doc["target"]
        if not isinstance(raw_target, dict):
            problems.append(
                f"target section in {path} must be a JSON object, got {type(raw_target).__name__}"
            )
        else:
            if "current" in raw_target:
                cur = raw_target["current"]
                if cur is None:
                    target_current = None
                elif isinstance(cur, str):
                    if not (os.path.isabs(cur) and os.path.splitdrive(cur)[0]):
                        problems.append(
                            f"target.current in {path} must be an absolute path, got {cur!r}"
                        )
                        target_current = None
                    else:
                        target_current = cur
                else:
                    problems.append(
                        f"target.current in {path} must be a string or null, got {type(cur).__name__}"
                    )
            if "recent" in raw_target:
                rec = raw_target["recent"]
                if not isinstance(rec, list):
                    problems.append(
                        f"target.recent in {path} must be a list, got {type(rec).__name__}"
                    )
                else:
                    valid_recent: list[str] = []
                    for item in rec:
                        if isinstance(item, str):
                            valid_recent.append(item)
                        else:
                            problems.append(
                                f"target.recent entries in {path} must be strings, got {item!r}"
                            )
                    if len(valid_recent) > MAX_RECENT:
                        problems.append(
                            f"target.recent in {path} has {len(valid_recent)} entries; "
                            f"at most {MAX_RECENT} kept (extras are a problem)"
                        )
                        target_recent = tuple(valid_recent[:MAX_RECENT])
                    else:
                        target_recent = tuple(valid_recent)

    trusted_list: list[TrustedEntry] = []
    if "trusted" in doc:
        raw_trusted = doc["trusted"]
        if not isinstance(raw_trusted, list):
            problems.append(
                f"trusted section in {path} must be a list, got {type(raw_trusted).__name__}"
            )
        else:
            for entry in raw_trusted:
                if not isinstance(entry, dict):
                    problems.append(
                        f"trusted entry in {path} must be an object, got {type(entry).__name__}"
                    )
                    continue
                if "path" not in entry or "trusted_at" not in entry or "verify" not in entry:
                    problems.append(
                        f"trusted entry in {path} missing required keys ('path', 'trusted_at', 'verify'): {entry!r}"
                    )
                    continue
                p = entry["path"]
                t = entry["trusted_at"]
                v = entry["verify"]
                if not isinstance(p, str) or not p.strip():
                    problems.append(
                        f"trusted entry path in {path} must be a non-empty string, got {p!r}"
                    )
                    continue
                if not (os.path.isabs(p) and os.path.splitdrive(p)[0]):
                    problems.append(
                        f"trusted entry path in {path} must be an absolute path, got {p!r}"
                    )
                    continue
                if not isinstance(t, str) or not t.strip():
                    problems.append(
                        f"trusted entry trusted_at in {path} must be a non-empty string, got {t!r}"
                    )
                    continue
                if v is not None and (not isinstance(v, str) or not v.strip()):
                    problems.append(
                        f"trusted entry verify in {path} must be a non-empty string or null, got {v!r}"
                    )
                    continue
                trusted_list.append(TrustedEntry(path=p, trusted_at=t, verify=v))

    extra: dict[str, Any] = {}
    for k, v in doc.items():
        if k not in ("version", "settings", "target", "trusted"):
            extra[k] = v

    return LoadedSettings(
        values=values,
        target_current=target_current,
        target_recent=target_recent,
        trusted=tuple(trusted_list),
        extra=extra,
        problems=tuple(problems),
    )


def apply_to_environ(loaded: LoadedSettings, environ: MutableMapping[str, str]) -> frozenset[str]:
    """Apply loaded settings to the environment.

    For each setting in loaded.values:
    - If the name is already in environ (even if blank ""), leave it and mark locked.
    - Otherwise set environ[name] = value.
    Returns the frozenset of locked setting names.
    """
    locked: set[str] = set()
    for name, value in loaded.values.items():
        if name in environ:
            locked.add(name)
        else:
            environ[name] = value
    return frozenset(locked)


def coerce_raw_value(s: Setting, val: Any) -> Any:
    """Coerce a raw value (e.g. string from .env or JSON) to a candidate typed value for check_value."""
    candidate = val
    if isinstance(val, str):
        if s.kind == "flag":
            low = val.strip().lower()
            if low in ("1", "true", "yes", "on"):
                candidate = True
            elif low in ("0", "false", "no", "off"):
                candidate = False
        elif s.kind in ("seconds", "fraction"):
            try:
                candidate = float(val)
            except (ValueError, TypeError):
                pass
    return candidate


def save(
    path: str,
    *,
    values: Mapping[str, Any] | None = None,
    target_current: str | None = None,
    target_recent: Sequence[str] | None = None,
    trusted: Sequence[TrustedEntry | Mapping[str, Any]] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> None:
    """Save settings atomically to path with version 1.

    Writes <path>.tmp in the same folder, then os.replace. Never writes a setting name
    outside the registry.
    """
    out_settings: dict[str, Any] = {}
    if values:
        for name, val in values.items():
            s = setting(name)
            if s is None:
                continue
            candidate = coerce_raw_value(s, val)
            env_text, prob = check_value(s, candidate)
            if prob is not None or env_text is None:
                continue
            out_settings[name] = to_json_value(s, env_text)

    recent_list = list(target_recent) if target_recent else []
    out_target: dict[str, Any] = {
        "current": target_current,
        "recent": recent_list[:MAX_RECENT],
    }

    out_trusted: list[dict[str, Any]] = []
    if trusted:
        for item in trusted:
            if isinstance(item, TrustedEntry):
                out_trusted.append({
                    "path": item.path,
                    "trusted_at": item.trusted_at,
                    "verify": item.verify,
                })
            elif isinstance(item, dict):
                out_trusted.append({
                    "path": item["path"],
                    "trusted_at": item["trusted_at"],
                    "verify": item.get("verify"),
                })

    doc: dict[str, Any] = {
        "version": FILE_VERSION,
        "settings": out_settings,
        "target": out_target,
        "trusted": out_trusted,
    }
    if extra:
        for k, v in extra.items():
            if k not in doc:
                doc[k] = v

    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)

    tmp_path = path + ".tmp"
    json_text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(json_text)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                # Best-effort temp file cleanup; the outer OSError is returned below.
                pass


_KEEP = object()


def update_file(
    path: str,
    *,
    target_current: Any = _KEEP,
    target_recent: Any = _KEEP,
    trusted: Any = _KEEP,
    extra_updates: Mapping[str, Any] | None = None,
    settings_updates: Mapping[str, Any | None] | None = None,
) -> str | None:
    """Update specific sections of settings.json atomically.

    Reads raw JSON from path, replaces only the sections given, updates settings
    when settings_updates is given (otherwise leaves the settings section unchanged),
    and writes atomically. Returns None on success, or a problem string on failure.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        doc: dict[str, Any] = {
            "version": FILE_VERSION,
            "settings": {},
            "target": {"current": None, "recent": []},
            "trusted": [],
        }
    except OSError as err:
        return f"could not read settings file {path}: {err}"
    else:
        try:
            doc = json.loads(content)
        except json.JSONDecodeError as err:
            return f"malformed JSON in settings file {path}: {err}"

        if not isinstance(doc, dict):
            return f"settings file {path} top-level must be a JSON object, got {type(doc).__name__}"

        version = doc.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version != FILE_VERSION:
            return (
                f"settings file {path} has version {version!r} (expected {FILE_VERSION}): "
                "from a newer build and was ignored"
            )

    if target_current is not _KEEP or target_recent is not _KEEP:
        if "target" not in doc or not isinstance(doc["target"], dict):
            doc["target"] = {"current": None, "recent": []}
        if target_current is not _KEEP:
            doc["target"]["current"] = target_current
        if target_recent is not _KEEP:
            rec_list = list(target_recent) if target_recent else []
            doc["target"]["recent"] = rec_list[:MAX_RECENT]

    if trusted is not _KEEP:
        out_trusted: list[dict[str, Any]] = []
        if trusted:
            for item in trusted:
                if isinstance(item, TrustedEntry):
                    out_trusted.append({
                        "path": item.path,
                        "trusted_at": item.trusted_at,
                        "verify": item.verify,
                    })
                elif isinstance(item, dict):
                    out_trusted.append({
                        "path": item["path"],
                        "trusted_at": item["trusted_at"],
                        "verify": item.get("verify"),
                    })
        doc["trusted"] = out_trusted

    if extra_updates:
        for k, v in extra_updates.items():
            if k not in ("version", "settings", "target", "trusted"):
                if isinstance(doc.get(k), dict) and isinstance(v, dict):
                    doc[k] = {**doc[k], **v}
                else:
                    doc[k] = v

    if settings_updates is not None:
        raw_settings = doc.get("settings")
        new_settings = dict(raw_settings) if isinstance(raw_settings, dict) else {}
        for name, raw_val in settings_updates.items():
            s = setting(name)
            if s is None:
                continue
            if raw_val is None:
                new_settings.pop(name, None)
            else:
                env_text, prob = check_value(s, raw_val)
                if prob is not None or env_text is None:
                    return prob
                new_settings[name] = to_json_value(s, env_text)
        doc["settings"] = new_settings

    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)

    tmp_path = path + ".tmp"
    json_text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(json_text)
        os.replace(tmp_path, path)
    except OSError as err:
        return f"could not write settings file {path}: {err}"
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                # Best-effort temp file cleanup; the outer OSError is returned below.
                pass

    return None


# Written once on the main thread at startup (apply_settings_file / remember_startup)
# and in tests; read-only thereafter.
_startup_state: tuple[LoadedSettings, frozenset[str]] | None = None
_launch_names: frozenset[str] = frozenset()


def remember_startup(loaded: LoadedSettings, locked: frozenset[str]) -> None:
    """Remember the settings loaded at application startup and the set of locked names."""
    global _startup_state
    _startup_state = (loaded, frozenset(locked))


def startup_state() -> tuple[LoadedSettings, frozenset[str]] | None:
    """Return the startup state (loaded_settings, locked_names) if remembered, else None."""
    return _startup_state


def launch_names() -> frozenset[str]:
    """Return the set of setting names present in the environment before settings.json was applied."""
    return _launch_names


def apply_settings_file(
    environ: MutableMapping[str, str] = os.environ,
    out: Callable[[str], Any] = print,
) -> None:
    """Load settings from settings.json, apply them to environ, and record startup state.

    Prints any problems encountered, and a summary line if settings values were read.
    A problem never stops the application or raises an exception.
    """
    global _launch_names
    _launch_names = frozenset(s.name for s in SETTINGS if s.name in environ)
    path = settings_path(environ)
    loaded = load(path)
    locked = apply_to_environ(loaded, environ)
    remember_startup(loaded, locked)

    for problem in loaded.problems:
        out(f"[Shadow Cursor] settings.json: {problem}")

    if loaded.values:
        n = len(loaded.values)
        k = len(locked)
        if k > 0:
            names = ", ".join(sorted(locked))
            out(
                f"[Shadow Cursor] Settings: {n} from settings.json; "
                f"{k} set by a flag or the environment instead: {names}"
            )
        else:
            out(f"[Shadow Cursor] Settings: {n} from settings.json")
