"""
The settings editor (#056, #067 Decision 5): Qt-free settings editor and rules engine.

Holds every rule: validation, when a change applies (now, next_session, restart),
locked settings (from launch flags or the environment), sources, writing to settings.json,
and updating live config objects.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any

from src import settings_store


PAGES: tuple[tuple[str, tuple[tuple[str, tuple[str, ...]], ...]], ...] = (
    (
        "Agents",
        (
            (
                "Frontline",
                (
                    "SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL",
                    "SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT",
                    "SHADOW_CURSOR_FRONTLINE_AGY_MODEL",
                    "SHADOW_CURSOR_HERMES_MODEL",
                    "SHADOW_CURSOR_HERMES_REASONING",
                    "SHADOW_CURSOR_PI_MODEL",
                    "SHADOW_CURSOR_PI_EFFORT",
                ),
            ),
            (
                "Middle-man",
                (
                    "SHADOW_CURSOR_MIDDLEMAN_ENABLED",
                    "SHADOW_CURSOR_MIDDLEMAN_ENGINE",
                    "SHADOW_CURSOR_MIDDLEMAN_CLAUDE_MODEL",
                    "SHADOW_CURSOR_MIDDLEMAN_CLAUDE_EFFORT",
                    "SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL",
                    "SHADOW_CURSOR_MIDDLEMAN_PI_MODEL",
                    "SHADOW_CURSOR_MIDDLEMAN_PI_THINKING",
                    "SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER",
                    "SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA",
                    "SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC",
                ),
            ),
            (
                "Orchestrator",
                (
                    "SHADOW_CURSOR_ORCHESTRATOR_ENABLED",
                    "SHADOW_CURSOR_ORCHESTRATOR_ENGINE",
                    "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL",
                    "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_EFFORT",
                    "SHADOW_CURSOR_ORCHESTRATOR_AGY_MODEL",
                ),
            ),
            (
                "Workers",
                (
                    "SHADOW_CURSOR_WORKER_CLAUDE_MODEL",
                    "SHADOW_CURSOR_WORKER_CLAUDE_EFFORT",
                    "SHADOW_CURSOR_WORKER_AGY_MODEL",
                ),
            ),
        ),
    ),
    (
        "Display",
        (
            (
                "HUD",
                (
                    "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC",
                    "SHADOW_CURSOR_HUD_FADE_AFTER_SEC",
                    "SHADOW_CURSOR_HUD_WAKE_HOVER_SEC",
                    "SHADOW_CURSOR_HUD_ANSWER_HOLD_SEC",
                    "SHADOW_CURSOR_HUD_BAR_OPACITY",
                    "SHADOW_CURSOR_HUD_PANEL_OPACITY",
                ),
            ),
            (
                "Response card",
                (
                    "SHADOW_CURSOR_RESPONSE_HOLD_SEC",
                    "SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC",
                ),
            ),
        ),
    ),
)


DEFAULTS: dict[str, Any] = {
    "SHADOW_CURSOR_ORCHESTRATOR_ENABLED": False,
    "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "claude",
    "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL": "claude-opus-5-5",
    "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_EFFORT": "medium",
    "SHADOW_CURSOR_ORCHESTRATOR_AGY_MODEL": "gemini-4-neon-high",
    "SHADOW_CURSOR_WORKER_CLAUDE_MODEL": "claude-sonnet-5-5",
    "SHADOW_CURSOR_WORKER_CLAUDE_EFFORT": "medium",
    "SHADOW_CURSOR_WORKER_AGY_MODEL": "gemini-helium-medium",
    "SHADOW_CURSOR_MIDDLEMAN_ENGINE": "claude",
    "SHADOW_CURSOR_MIDDLEMAN_CLAUDE_MODEL": "claude-opus-5-5",
    "SHADOW_CURSOR_MIDDLEMAN_CLAUDE_EFFORT": "high",
    "SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL": "gemini-helium-medium",
    "SHADOW_CURSOR_MIDDLEMAN_PI_MODEL": "gemma4:31b",
    "SHADOW_CURSOR_MIDDLEMAN_PI_THINKING": "off",
    "SHADOW_CURSOR_MIDDLEMAN_ENABLED": True,
    "SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER": True,
    "SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA": False,
    "SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC": 1800.0,
    "SHADOW_CURSOR_HERMES_MODEL": "ollama/gemma4:31b",
    "SHADOW_CURSOR_HERMES_REASONING": "low",
    "SHADOW_CURSOR_PI_MODEL": "gemma4:31b",
    "SHADOW_CURSOR_PI_EFFORT": "medium",
    "SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL": "claude-sonnet-5-5",
    "SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT": "medium",
    "SHADOW_CURSOR_FRONTLINE_AGY_MODEL": "gemini-helium-medium",
    "SHADOW_CURSOR_RESPONSE_HOLD_SEC": 15.0,
    "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": 4.0,
    "SHADOW_CURSOR_HUD_FADE_AFTER_SEC": 2.0,
    "SHADOW_CURSOR_HUD_WAKE_HOVER_SEC": 0.5,
    "SHADOW_CURSOR_HUD_ANSWER_HOLD_SEC": 6.0,
    "SHADOW_CURSOR_HUD_BAR_OPACITY": 0.95,
    "SHADOW_CURSOR_HUD_PANEL_OPACITY": 0.92,
    "SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC": 10.0,
}


def LIVE_TARGETS() -> dict[str, tuple[object, str]]:
    """Return a mapping from every setting name in PAGES to (config_singleton, field_name)."""
    from src.config import (
        ENGINE_CONFIG,
        HUD_CONFIG,
        MIDDLEMAN_CONFIG,
        ORCHESTRATION_CONFIG,
        VISUAL_CONFIG,
    )

    return {
        # Frontline -> ENGINE_CONFIG
        "SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL": (ENGINE_CONFIG, "claude_model"),
        "SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT": (ENGINE_CONFIG, "claude_effort"),
        "SHADOW_CURSOR_FRONTLINE_AGY_MODEL": (ENGINE_CONFIG, "agy_model"),
        "SHADOW_CURSOR_HERMES_MODEL": (ENGINE_CONFIG, "hermes_model"),
        "SHADOW_CURSOR_HERMES_REASONING": (ENGINE_CONFIG, "hermes_effort"),
        "SHADOW_CURSOR_PI_MODEL": (ENGINE_CONFIG, "pi_model"),
        "SHADOW_CURSOR_PI_EFFORT": (ENGINE_CONFIG, "pi_effort"),
        # Middle-man -> MIDDLEMAN_CONFIG
        "SHADOW_CURSOR_MIDDLEMAN_ENABLED": (MIDDLEMAN_CONFIG, "enabled"),
        "SHADOW_CURSOR_MIDDLEMAN_ENGINE": (MIDDLEMAN_CONFIG, "engine"),
        "SHADOW_CURSOR_MIDDLEMAN_CLAUDE_MODEL": (MIDDLEMAN_CONFIG, "claude_model"),
        "SHADOW_CURSOR_MIDDLEMAN_CLAUDE_EFFORT": (MIDDLEMAN_CONFIG, "claude_effort"),
        "SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL": (MIDDLEMAN_CONFIG, "agy_model"),
        "SHADOW_CURSOR_MIDDLEMAN_PI_MODEL": (MIDDLEMAN_CONFIG, "pi_model"),
        "SHADOW_CURSOR_MIDDLEMAN_PI_THINKING": (MIDDLEMAN_CONFIG, "pi_thinking"),
        "SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER": (MIDDLEMAN_CONFIG, "frontline_auto_deeper"),
        "SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA": (MIDDLEMAN_CONFIG, "look_requires_toggle"),
        "SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC": (MIDDLEMAN_CONFIG, "idle_stop_sec"),
        # Orchestrator & Workers -> ORCHESTRATION_CONFIG
        "SHADOW_CURSOR_ORCHESTRATOR_ENABLED": (ORCHESTRATION_CONFIG, "enabled"),
        "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": (ORCHESTRATION_CONFIG, "orchestrator_engine"),
        "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL": (ORCHESTRATION_CONFIG, "orchestrator_claude_model"),
        "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_EFFORT": (ORCHESTRATION_CONFIG, "orchestrator_claude_effort"),
        "SHADOW_CURSOR_ORCHESTRATOR_AGY_MODEL": (ORCHESTRATION_CONFIG, "orchestrator_agy_model"),
        "SHADOW_CURSOR_WORKER_CLAUDE_MODEL": (ORCHESTRATION_CONFIG, "worker_claude_model"),
        "SHADOW_CURSOR_WORKER_CLAUDE_EFFORT": (ORCHESTRATION_CONFIG, "worker_claude_effort"),
        "SHADOW_CURSOR_WORKER_AGY_MODEL": (ORCHESTRATION_CONFIG, "worker_agy_model"),
        # HUD -> HUD_CONFIG
        "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (HUD_CONFIG, "roll_up_after_sec"),
        "SHADOW_CURSOR_HUD_FADE_AFTER_SEC": (HUD_CONFIG, "fade_after_sec"),
        "SHADOW_CURSOR_HUD_WAKE_HOVER_SEC": (HUD_CONFIG, "wake_hover_sec"),
        "SHADOW_CURSOR_HUD_ANSWER_HOLD_SEC": (HUD_CONFIG, "answer_hold_sec"),
        "SHADOW_CURSOR_HUD_BAR_OPACITY": (HUD_CONFIG, "bar_alpha"),
        "SHADOW_CURSOR_HUD_PANEL_OPACITY": (HUD_CONFIG, "panel_alpha"),
        # Response card -> VISUAL_CONFIG
        "SHADOW_CURSOR_RESPONSE_HOLD_SEC": (VISUAL_CONFIG, "response_card_hold_sec"),
        "SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC": (VISUAL_CONFIG, "response_card_error_hold_sec"),
    }


@dataclass(frozen=True)
class Row:
    name: str
    label: str
    kind: str
    choices: tuple[str, ...]
    low: float | None
    high: float | None
    value: Any            # the live value, typed (str, bool, float)
    source: str           # "default" | "settings.json" | "launch"
    locked: bool          # set by a launch flag or the environment (P1's locked names)
    applies: str          # "now" | "next_session" | "restart"


@dataclass(frozen=True)
class Change:
    ok: bool
    message: str          # one sentence for the page's status line


class SettingsEditor:
    def __init__(
        self,
        path: str,
        locked: Iterable[str],
        *,
        environ: MutableMapping[str, str] = os.environ,
        targets: Mapping[str, tuple[object, str]] | None = None,
        recycle: Callable[[str], bool] | None = None,
        dotenv: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        self.path = path
        self.locked = set(locked)
        self.environ = environ
        self._targets = targets
        self.recycle = recycle
        self._dotenv = dotenv

    def _get_targets(self) -> Mapping[str, tuple[object, str]]:
        if self._targets is not None:
            return self._targets
        return LIVE_TARGETS()

    def rows(self, page: str) -> list[tuple[str, list[Row]]]:
        """Return the sections and rows for the given page name in PAGES order."""
        page_sections: tuple[tuple[str, tuple[str, ...]], ...] | None = None
        for title, sections in PAGES:
            if title == page:
                page_sections = sections
                break
        if page_sections is None:
            return []

        loaded = settings_store.load(self.path)
        targets = self._get_targets()

        result: list[tuple[str, list[Row]]] = []
        for section_title, names in page_sections:
            section_rows: list[Row] = []
            for name in names:
                s = settings_store.setting(name)
                if s is None:
                    continue
                is_locked = name in self.locked
                source = "launch" if is_locked else ("settings.json" if name in loaded.values else "default")

                target = targets.get(name)
                if target is not None:
                    obj, field_name = target
                    raw_val = getattr(obj, field_name)
                    if s.kind == "flag":
                        val: Any = bool(raw_val)
                    elif s.kind in ("seconds", "fraction"):
                        val = float(raw_val)
                    else:
                        val = str(raw_val) if raw_val is not None else ""
                else:
                    val = ""

                low = float(s.low) if s.low is not None else None
                high = float(s.high) if s.high is not None else None

                section_rows.append(
                    Row(
                        name=s.name,
                        label=s.label,
                        kind=s.kind,
                        choices=s.choices,
                        low=low,
                        high=high,
                        value=val,
                        source=source,
                        locked=is_locked,
                        applies=s.applies,
                    )
                )
            result.append((section_title, section_rows))

        return result

    def set(self, name: str, raw: Any) -> Change:
        """Validate and set a setting's value, saving to file and updating live config when applicable."""
        s = settings_store.setting(name)
        if s is None:
            return Change(False, f"Unknown setting {name!r}")
        if name in self.locked:
            return Change(False, f"{s.label} is set at launch, so it can't be changed here.")

        env_text, prob = settings_store.check_value(s, raw)
        if prob is not None or env_text is None:
            return Change(False, prob or f"Invalid value {raw!r}")

        write_prob = settings_store.update_file(self.path, settings_updates={name: raw})
        if write_prob is not None:
            return Change(False, write_prob)

        if s.kind == "flag":
            converted_value: Any = env_text == "1"
        elif s.kind in ("seconds", "fraction"):
            converted_value = float(env_text)
        else:
            converted_value = str(env_text)

        if s.applies in ("now", "next_session"):
            targets = self._get_targets()
            target = targets.get(name)
            if target is not None:
                obj, field_name = target
                setattr(obj, field_name, converted_value)
            self.environ[name] = env_text

        if name in (
            "SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL",
            "SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT",
        ):
            if self.recycle is not None:
                self.recycle("claude")
        elif name == "SHADOW_CURSOR_FRONTLINE_AGY_MODEL":
            if self.recycle is not None:
                self.recycle("agy")

        if s.applies == "now":
            msg = f"{s.label}: saved. It applies now."
        elif s.applies == "next_session":
            msg = f"{s.label}: saved. It applies from that agent's next session."
        elif s.applies == "restart":
            msg = f"{s.label}: saved. It applies after you restart Shadow Cursor."
        else:
            msg = f"{s.label}: saved."

        return Change(True, msg)

    def clear(self, name: str) -> Change:
        """Remove a setting from settings.json and restore its default or .env value."""
        s = settings_store.setting(name)
        if s is None:
            return Change(False, f"Unknown setting {name!r}")
        if name in self.locked:
            return Change(False, f"{s.label} is set at launch, so it can't be changed here.")

        write_prob = settings_store.update_file(self.path, settings_updates={name: None})
        if write_prob is not None:
            return Change(False, write_prob)

        if self._dotenv is not None:
            dotenv_map = self._dotenv()
        else:
            from src.config import dotenv_settings
            dotenv_map = dotenv_settings()

        from_dotenv = False
        raw_dotenv = None
        restored_value = None

        if name in dotenv_map and dotenv_map[name] is not None:
            raw_dotenv = str(dotenv_map[name])
            candidate = settings_store.coerce_raw_value(s, raw_dotenv)
            env_text, prob = settings_store.check_value(s, candidate)
            if prob is None and env_text is not None:
                if s.kind == "flag":
                    restored_value = env_text == "1"
                elif s.kind in ("seconds", "fraction"):
                    restored_value = float(env_text)
                else:
                    restored_value = str(env_text)
                from_dotenv = True

        if not from_dotenv:
            restored_value = DEFAULTS.get(name)

        source_desc = "from .env" if from_dotenv else "the default"

        if s.applies in ("now", "next_session"):
            targets = self._get_targets()
            target = targets.get(name)
            if target is not None:
                obj, field_name = target
                setattr(obj, field_name, restored_value)

            if from_dotenv and raw_dotenv is not None:
                self.environ[name] = raw_dotenv
            else:
                self.environ.pop(name, None)

            if name in (
                "SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL",
                "SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT",
            ):
                if self.recycle is not None:
                    self.recycle("claude")
            elif name == "SHADOW_CURSOR_FRONTLINE_AGY_MODEL":
                if self.recycle is not None:
                    self.recycle("agy")

        if s.kind == "flag":
            val_str = "on" if restored_value else "off"
        elif s.kind == "seconds":
            val_str = f"{float(restored_value):.1f} s"
        elif s.kind == "fraction":
            val_str = f"{float(restored_value):.2f}"
        else:
            val_str = str(restored_value)

        if s.applies == "now":
            second = "It applies now."
        elif s.applies == "next_session":
            second = "It applies from that agent's next session."
        elif s.applies == "restart":
            second = "It applies after you restart Shadow Cursor."
        else:
            second = ""

        msg = f"{s.label}: back to {val_str} ({source_desc}). {second}".strip()
        return Change(True, msg)
