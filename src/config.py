"""
Configuration parameters for Shadow Cursor.
"""

import math
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Optional

from src.theme import (
    COLOR_DRAWING_BUBBLE_BORDER,
    COLOR_DRAWING_CAPTION_PLATE,
    COLOR_DRAWING_HIGHLIGHT,
    COLOR_DRAWING_MUTED,
    COLOR_DRAWING_TEXT,
    COLOR_STATUS_ALERT_BASE,
    COLOR_STATUS_WARNING_PILL,
)

# The most effects one outside drawing command may carry: the bridge's payloads reject more (422)
# and the MCP tool schemas state it, both from this constant.
MAX_EFFECTS = 8

try:
    from dotenv import dotenv_values, find_dotenv, load_dotenv
except ImportError:
    dotenv_values = None
    find_dotenv = None
    load_dotenv = None


def _load_dotenv(environ=os.environ, dotenv_path=None) -> None:
    """Load `.env` (it never overrides a variable that is already set), unless
    SHADOW_CURSOR_SKIP_DOTENV is "1" in `environ`. The tests set that switch (#088), so a user's
    `.env` settings, a target repo say, can't reach the suite; it is an environment variable, not a
    patch, so subprocesses the tests start inherit it. `dotenv_path` None keeps python-dotenv's
    lookup, which starts at this file."""
    if environ.get("SHADOW_CURSOR_SKIP_DOTENV") == "1" or load_dotenv is None:
        return
    load_dotenv(dotenv_path)


_load_dotenv()


_logged_warnings: set[str] = set()
_logged_warnings_lock = threading.Lock()


def _log_once(msg: str) -> None:
    """Print each distinct warning at most once, without importing src.transcript."""
    with _logged_warnings_lock:
        if msg in _logged_warnings:
            return
        _logged_warnings.add(msg)
    print(f"[Shadow Cursor] {msg}", flush=True)


def dotenv_settings(environ=os.environ, dotenv_path=None) -> dict[str, str]:
    """Return key-value pairs from .env without loading them into the environment."""
    if environ.get("SHADOW_CURSOR_SKIP_DOTENV") == "1" or dotenv_values is None or find_dotenv is None:
        return {}
    try:
        path = dotenv_path or find_dotenv()
        if not path:
            return {}
        raw = dotenv_values(path)
        if not isinstance(raw, dict):
            return {}
        return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
    except Exception as exc:  # noqa: BLE001 -- best-effort .env read; log once and fall back to {}
        _log_once(f"config: could not read .env settings: {exc}")
        return {}


def _env_text(name: str) -> Optional[str]:
    """The environment variable's value with surrounding whitespace removed, or None when it is
    unset or blank."""
    value = os.environ.get(name, "").strip()
    return value or None


def _env_csv_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """The variable's comma-separated values, with whitespace and quotes stripped; blank entries dropped."""
    value = _env_text(name)
    if value is None:
        return default
    items = tuple(item.strip().strip('"').strip() for item in value.split(","))
    return tuple(item for item in items if item)


def _env_float(name: str, default: float) -> float:
    """The environment variable's float value when set, finite and parsable, otherwise default."""
    text = _env_text(name)
    if text is not None:
        try:
            val = float(text)
            if math.isfinite(val):
                return val
        except (ValueError, TypeError):
            pass
    return default

OLLAMA_KEY_SCRIPT_SETTING = "SHADOW_CURSOR_OLLAMA_KEY_SCRIPT"
# A Node script that prints an Ollama Cloud key (a key rotator, say). No default: unset means Ollama
# Cloud needs SHADOW_CURSOR_PI_OLLAMA_API_KEY, and the default endpoint is the local Ollama.
_OLLAMA_KEY_SCRIPT = _env_text(OLLAMA_KEY_SCRIPT_SETTING) or ""


@dataclass
class EngineConfig:
    agy_bin: str = "agy.exe"
    agy_model: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_FRONTLINE_AGY_MODEL") or "gemini-helium-medium"
    )  # Default updated in #172 (was gemini-3.8-flash-medium, no longer in `agy models`)
    turn_timeout_sec: float = 180.0   # Backstop; a normal AGY turn is 20-60s (internal notes)
    # agy's working directory and where prompt-bar screenshots are written
    workspace_dir: str = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ShadowCursor", "agy")
    # Each engine's own home/config folder, so the user's CLI setup never reaches the prompt bar (#017).
    # Kept apart from the working folders: agy may read the screenshot folder, never its own config.
    profiles_dir: str = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ShadowCursor", "engines")
    agy_use_ai_credits: bool = True  # User choice 2026-09-17: same billing as the user's own agy
    claude_bin: str = "claude"
    claude_model: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL") or "claude-sonnet-5-5"
    )   # User choice 2026-09-30: Sonnet 5.5 (was claude-sonnet-5, chosen 2026-09-17, ~3s per pointing turn, internal notes)
    claude_effort: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT") or "medium"
    )  # User choice 2026-09-17: 9/10 vs 7/10 pointer hits at ~+1.2 s (internal notes)
    claude_workspace_dir: str = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ShadowCursor", "claude")
    hermes_bin: str = os.environ.get("SHADOW_CURSOR_HERMES_BIN", "hermes")
    hermes_model: str = os.environ.get("SHADOW_CURSOR_HERMES_MODEL", "ollama/gemma4:31b")
    hermes_effort: Optional[str] = os.environ.get("SHADOW_CURSOR_HERMES_REASONING", "low")
    hermes_workspace_dir: str = os.environ.get(
        "SHADOW_CURSOR_HERMES_WORKSPACE",
        os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ShadowCursor", "hermes")
    )
    hermes_turns_per_session: int = int(os.environ.get("SHADOW_CURSOR_HERMES_TURNS_PER_SESSION", "10"))
    pi_bin: str = os.environ.get("SHADOW_CURSOR_PI_BIN", "pi")
    pi_model: str = os.environ.get("SHADOW_CURSOR_PI_MODEL", "gemma4:31b")
    pi_effort: str = os.environ.get("SHADOW_CURSOR_PI_EFFORT", "medium")
    pi_timeout: float = 120.0
    pi_turns: int = 10
    ollama_key_script: str = _OLLAMA_KEY_SCRIPT
    pi_ollama_endpoint: str = os.environ.get(
        "SHADOW_CURSOR_PI_OLLAMA_ENDPOINT",
        "https://ollama.com/v1" if os.path.exists(_OLLAMA_KEY_SCRIPT) else "http://localhost:11434"
    )
    pi_ollama_api_key: Optional[str] = os.environ.get("SHADOW_CURSOR_PI_OLLAMA_API_KEY")
    pi_vision_models: tuple[str, ...] = field(
        default_factory=lambda: _env_csv_list("SHADOW_CURSOR_PI_VISION_MODELS", ("gemma4:31b",))
    )
    # Every Claude turn carries a screenshot; start a fresh session after this many so context stays small
    claude_turns_per_session: int = 10
    # Only the engine in use stays resident (#018 AC #2). The other is suspended on a switch,
    # freeing ~290 MB (agy) or ~380 MB (Claude) (internal notes) at the cost
    # of a cold start on the first prompt after switching. True keeps both warm as before.
    keep_inactive_engine_resident: bool = False
    screenshot_max_dimension: int = 1280  # Clicky's capture size
    screenshot_jpeg_quality: int = 80
    screenshots_to_keep: int = 10


    @property
    def agy_profile_dir(self) -> str:
        return os.path.join(self.profiles_dir, "agy")

    @property
    def agy_log_dir(self) -> str:
        return os.path.join(self.agy_profile_dir, ".gemini", "antigravity-cli", "log")

    @property
    def claude_profile_dir(self) -> str:
        return os.path.join(self.profiles_dir, "claude")

    @property
    def agents_claude_profile_dir(self) -> str:
        """#038 O6 (decision 1): the one shared login of every Claude orchestration session (the
        orchestrator and every Claude worker): their CLAUDE_CONFIG_DIR. Derived from
        `profiles_dir`, like the frontline's. Signed in once with
        `python -m src.engine_profiles login agents`."""
        return os.path.join(self.profiles_dir, "agents", "claude")


def ollama_key_command(script: str) -> str:
    """The `!<command>` form of a key script, as Pi's models.json and the web tools run it through a
    shell: forward slashes, and quoted only when the path needs it."""
    path = script.replace("\\", "/")
    if any(ch.isspace() or ch in "&()^;" for ch in path):
        path = f'"{path}"'
    return f"!node {path}"


def ollama_api_key(config: Optional["EngineConfig"] = None) -> str:
    """The Ollama API key for Pi's models.json and the middle-man's web tools (#094):
    `config.pi_ollama_api_key` when set, else the key script's command on `ollama.com` when the
    configured script exists, else the local placeholder `'ollama'`."""
    cfg = ENGINE_CONFIG if config is None else config
    if cfg.pi_ollama_api_key:
        return cfg.pi_ollama_api_key
    ollama_base = (cfg.pi_ollama_endpoint or "http://127.0.0.1:11434").rstrip("/")
    if "ollama.com" in ollama_base and os.path.exists(cfg.ollama_key_script):
        return ollama_key_command(cfg.ollama_key_script)
    return "ollama"


def ollama_key_hint(config: Optional["EngineConfig"] = None) -> str:
    """What to add to an Ollama failure when no key can be had: a message naming the setting, or ''
    when an API key or an existing key script is configured."""
    cfg = ENGINE_CONFIG if config is None else config
    if cfg.pi_ollama_api_key or os.path.exists(cfg.ollama_key_script):
        return ""
    state = "points to a missing file" if cfg.ollama_key_script else "is not set"
    return (
        f"{OLLAMA_KEY_SCRIPT_SETTING} {state}. For Ollama Cloud, set it to a Node script that "
        "prints a key, or set SHADOW_CURSOR_PI_OLLAMA_API_KEY."
    )


# The failures a key could explain: Ollama unreachable (the local one, used when no Cloud key is
# configured), the request refused, or the model not there.
_OLLAMA_KEY_FAILURE = re.compile(
    r"connect|ECONN|fetch failed|could not reach|timed out|\b40[134]\b|unauthori[sz]ed|api[ _-]?key|not found",
    re.IGNORECASE,
)


def with_ollama_hint(error: Optional[str], config: Optional["EngineConfig"] = None) -> Optional[str]:
    """`error` with `ollama_key_hint` after it, when a key could explain the error and none is
    configured."""
    if not error or not _OLLAMA_KEY_FAILURE.search(error):
        return error
    hint = ollama_key_hint(config)
    return f"{error} ({hint})" if hint else error

@dataclass
class HistoryConfig:
    """
    Prompt-bar history (#032): one JSONL record per turn, and captures that are archived, never deleted.
    Both live under %LOCALAPPDATA%\\ShadowCursor as plain files, next to the engine folders.
    """
    transcripts_dir: str = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ShadowCursor", "transcripts")
    archive_dir: str = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ShadowCursor", "archive", "screenshots")
    # The off-switch for recording (user decision 2026-09-18). Captures are still archived rather than
    # deleted: never deleting them is a separate decision (2026-09-17).
    record_transcript: bool = True
    # A capture beyond the newest `screenshots_to_keep` is only archived once it is this old, so a
    # screenshot a queued turn has not used yet is never moved out from under it
    capture_stale_after_sec: float = 300.0

@dataclass
class BridgeConfig:
    host: str = "127.0.0.1"
    port: int = 32123

    @property
    def url(self) -> str:
        """The bridge's base URL, as an agent session's MCP server reaches it (#038 O5a)."""
        return f"http://{self.host}:{self.port}"

@dataclass
class AnimationConfig:
    fps: int = 60
    timer_interval_ms: int = 16  # ~60fps
    shadow_damping: float = 0.18 # Higher = snappier shadow, Lower = lazier shadow
    shadow_offset_x: int = 24    # Offset from real mouse cursor in idle mode
    shadow_offset_y: int = 24
    flight_duration_sec: float = 0.75
    default_dwell_sec: float = 3.0
    apex_scale: float = 1.35     # Scale factor at apex of flight
    apex_arc_height: float = 140 # Upward swoop in pixels
    idle_cursor_angle: float = -135.0 # Angle in degrees for resting pointer (North-West)
    # Overlay update rate limit: steady visual updates per second and burst size (backlog #013).
    # 3/s follows the guideline that content should not flash more than three times a second.
    overlay_updates_per_sec: float = 3.0
    overlay_update_burst: int = 5
    # When the overlay repaints, and how much of itself (backlog #018, logic in src/repaint.py).
    # Cursor movement, rotation and scaling below these draw the same frame, so it is skipped;
    # all three are well under one device pixel of visible difference.
    repaint_move_epsilon: float = 0.25
    repaint_angle_epsilon: float = 0.05
    repaint_scale_epsilon: float = 0.002
    # Padding on every dirty rectangle for antialiasing, the drop shadow and the border.
    repaint_rect_padding: float = 6.0
    # A full repaint every N frames clears residue from a rectangle computed slightly small.
    # At 60 FPS this is ~2 s, deliberately the same cadence as the topmost watchdog in overlay/window.py:
    # if that cadence changes, this follows it.
    full_repaint_interval_frames: int = 120

@dataclass
class VisualConfig:
    cursor_size: int = 24
    primary_color: str = COLOR_DRAWING_CAPTION_PLATE.upper()  # Sleek obsidian / dark slate shadow
    primary_border: str = COLOR_DRAWING_TEXT.upper()     # Crisp bright border for contrast across dark & light apps
    border_width: float = 1.5
    accent_color: str = COLOR_DRAWING_MUTED.upper()      # Cool slate accent
    shadow_opacity: float = 0.85
    bubble_bg: str = COLOR_DRAWING_CAPTION_PLATE.upper()  # Dark slate
    bubble_text: str = COLOR_DRAWING_TEXT.upper()         # Pure light
    bubble_border: str = COLOR_DRAWING_BUBBLE_BORDER.upper()
    bubble_font_family: str = "Segoe UI"
    bubble_font_size: int = 11
    response_card_hold_sec: float = float(os.environ.get("SHADOW_CURSOR_RESPONSE_HOLD_SEC", "15.0"))        # How long an answer stays on the response card
    response_card_error_hold_sec: float = field(
        default_factory=lambda: _env_float("SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC", 10.0)
    )
    response_card_fade_ms: int = 600
    response_card_max_height: int = 600         # Maximum card height ceiling before scrolling (#030)
    highlight_color: str = COLOR_DRAWING_HIGHLIGHT.upper()  # Sky blue box for [HIGHLIGHT] regions
    guidance_duration_sec: float = 15.0         # Lifetime of prompt-bar pins, highlights and captions
    tag_max_lifetime_sec: float = 120.0         # Longest lifetime a reply tag's for=N may ask for (#082 P2)
    drawing_engine: str = os.environ.get("SHADOW_CURSOR_DRAWING_ENGINE", "quick")
    # #081 A1b: the drawing store's limits (src/overlay/drawing/model.py). One cap per owner and no
    # total (plan D16): the layer's total is max_drawings_per_owner times the owners that draw.
    max_drawings_per_owner: int = 50            # Live drawings of every kind one owner may have
    max_items_per_command: int = 50             # Markers or regions one command may add; the rest are dropped
    max_points_per_path: int = 64               # Points in one path; the rest are dropped (#068)
    max_captions: int = 3                       # Captions showing at once, across all owners (D13)
    max_label_chars: int = 120                  # Longer labels are cut, ending in an ellipsis
    max_caption_chars: int = 240                # Longer captions are cut, ending in an ellipsis
    outside_default_lifetime_sec: float = 30.0  # Bridge/MCP drawings with no (or 0) duration go after this (D12)
    # #038 O7 (decisions 21 and 24): the AmbientRunPill, painted by OverlayWindow at the top centre
    # of the primary screen this many pixels from its top edge. For pill_notice_sec after an
    # attention/urgent notification it shows that notice's text (cut to pill_notice_max_chars)
    # in the urgency's colour instead of the run's summary.
    pill_top_margin: int = 12
    pill_notice_sec: float = 10.0
    pill_notice_max_chars: int = 80
    pill_attention_color: str = COLOR_STATUS_WARNING_PILL.upper()  # Amber: needs a look
    pill_urgent_color: str = COLOR_STATUS_ALERT_BASE.upper()       # Nocturne alert coral
    # #081 A3/A4a S0: effects and time defaults (model.py)
    fade_in_ms: int = 200
    fade_out_ms: int = 400
    pulse_period_ms: int = 1600
    pulse_amount: float = 0.20
    glow_radius: int = 12
    draw_on_ms: int = 800
    colour_to_ms: int = 800
    max_animating: int = 8
    # #081 A4a: text notes and formulas
    max_note_chars: int = 400
    max_note_lines: int = 8
    text_note_color: str = COLOR_DRAWING_TEXT.upper()
    text_note_outline_max_chars: int = 40
    text_note_max_width: int = 420
    text_note_font_px: int = 15
    max_formulas_per_note: int = 8
    max_pinned_math_bytes: int = 32 * 1024 * 1024
    caption_font_px: int = 16
    # #081 A4b: images and groups
    max_image_bytes: int = 64 * 1024 * 1024
    max_image_dimension: int = 4096
    max_unshown_images: int = 8

@dataclass
class NocturnePalette:
    """Nocturne Design System palette from Claude Design."""
    surface: str = "rgba(32, 34, 48, 0.94)"
    surface_bubble: str = "rgba(32, 34, 48, 0.96)"
    surface_dark: str = "rgba(21, 22, 38, 0.96)"
    border: str = "rgba(233, 233, 237, 0.16)"
    border_focused: str = "rgba(145, 132, 217, 0.45)"
    neutral_100: str = "#f3f5fe"
    accent: str = "#9184d9"
    accent_300: str = "#d2cefd"
    accent_900: str = "#2b2741"
    accent_glow: str = "rgba(145, 132, 217, 0.45)"
    success: str = "#7fc39a"
    alert: str = "#dc7f74"
    alert_bg: str = "#e8a79f"
    alert_text: str = "#e8a79f"
    text_primary: str = "#e9e9ed"
    text_muted: str = "rgba(233, 233, 237, 0.42)"

@dataclass
class CapsuleConfig:
    """Pointer-anchored prompt capsule & spring-leash deadzone configuration (#043)."""
    width: int = 420
    height: int = 44
    offset_x: int = 18
    offset_y: int = 18
    corner_radius: int = 14
    deadzone_radius: float = 30.0       # Range in pixels around capsule where it stays 100% still
    spring_stiffness: float = 0.18      # Damping matching shadow cursor (ANIMATION_CONFIG.shadow_damping)
    typing_pause_sec: float = 0.4
    min_width: int = 320
    max_width: int = 900
    max_input_lines: int = 4
    input_line_step: int = 19
    resize_margin: int = 6
    response_card_min_width: int = 420  # Minimum response card width in capsule mode (#114 P4)
    hold_after_focus_sec: float = 3.0   # Hold time after focus leaves before fade begins (#114 P3)
    fade_duration_ms: int = 220         # Duration of capsule fade out (#114 P3)
    presence_tick_ms: int = 100         # Presence timer tick interval while held (#114 P3)
    state_path: str = os.path.join(
        os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
        "ShadowCursor",
        "capsule.json",
    )

@dataclass
class HudConfig:
    """HUD and reading panel dimensions, presence timings, opacity and thread paging limits (#062)."""
    width: int = 700
    bar_height: int = 108
    max_input_lines: int = 4
    input_line_step: int = 19
    panel_height: int = 380
    min_width: int = 420
    min_panel_height: int = 160
    resize_margin: int = 6
    icon_size: int = 44
    top_fraction: float = 0.22
    monitor_margin: int = 8
    corner_radius: int = 16
    bar_alpha: float = field(
        default_factory=lambda: _env_float("SHADOW_CURSOR_HUD_BAR_OPACITY", 0.95)
    )
    panel_alpha: float = field(
        default_factory=lambda: _env_float("SHADOW_CURSOR_HUD_PANEL_OPACITY", 0.92)
    )
    dormant_hit_alpha: float = 0.03
    dormant_outline_alpha: float = 0.35
    clear_after_sec: float = 0.0
    roll_up_after_sec: float = field(
        default_factory=lambda: _env_float("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 4.0)
    )
    fade_after_sec: float = field(
        default_factory=lambda: _env_float("SHADOW_CURSOR_HUD_FADE_AFTER_SEC", 2.0)
    )
    wake_hover_sec: float = field(
        default_factory=lambda: _env_float("SHADOW_CURSOR_HUD_WAKE_HOVER_SEC", 0.5)
    )
    answer_hold_sec: float = field(
        default_factory=lambda: _env_float("SHADOW_CURSOR_HUD_ANSWER_HOLD_SEC", 6.0)
    )
    roll_duration_ms: int = 180
    fade_duration_ms: int = 220
    tick_ms: int = 100
    math_rebuild_delay_ms: int = 120
    state_path: str = os.path.join(
        os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
        "ShadowCursor",
        "hud.json",
    )
    first_page: int = 30
    page_size: int = 30
    max_in_memory: int = 200

@dataclass
class DashboardConfig:
    """Configuration for Full Shadow Dashboard Mode (Phase 1, #044)."""
    hotkey: str = "alt+f2"
    topbar_height: int = 48
    card_min_width: int = 320
    card_min_height: int = 180
    card_corner_radius: int = 14

def _env_flag_default_on(name: str) -> bool:
    """True unless the variable says off: `0`, `false`, `no` or `off` (any case). Unset or blank
    keeps the default, on."""
    value = _env_text(name)
    return value is None or value.lower() not in ("0", "false", "no", "off")


def _env_flag_default_off(name: str) -> bool:
    """False unless the variable says on: `1`, `true`, `yes` or `on` (any case). Unset or blank
    keeps the default, off."""
    value = _env_text(name)
    return value is not None and value.lower() in ("1", "true", "yes", "on")


@dataclass
class OrchestrationConfig:
    """Configuration for the orchestration engine (#038). Introduced in Phase 3 (ahead of the
    plan's own Phase 6 "config surface" item) specifically so worktree.verify() can take its
    command from here rather than hardcoding pytest -- Phase 6 will add the remaining engine/
    scheduler fields (orchestrator_engine, allow_model_elevation, etc.) to this same class."""
    # Off by default (#169): only `1`, `true`, `yes` or `on` (any case) turns it on.
    enabled: bool = field(default_factory=lambda: _env_flag_default_off("SHADOW_CURSOR_ORCHESTRATOR_ENABLED"))
    worktree_root: str | None = None  # None -> %LOCALAPPDATA%\\ShadowCursor\\worktrees\\<repo-name>\\, resolved by worktree.default_worktree_root()
    run_root: str | None = None  # None -> default_runs_root() in src/orchestration/ledger.py
    verify_command: str = "python -m pytest -q"
    max_workers: int = 3
    tick_interval_ms: int = 500
    # Mailbox caps (#038 O1 step 4, plan §4 Component A "Caps from config"): file_mail() refuses
    # (returns a MailRefusal, doesn't raise) past any of these.
    mail_hop_cap: int = 3  # plan §2: hops computed from the triggering delivery, tell counts too
    mail_unread_cap: int = 50  # per recipient -- list_unread() length before a new mail is refused
    mail_rate_cap: int = 20  # max messages from one sender to one recipient per mail_rate_window_sec
    mail_rate_window_sec: float = 60.0
    # #038 O2 (plan §4 Component B): planner.add_tasks()'s bound on a single batch's task count,
    # ported from the pre-O2 planner's own max_plan_tasks (git show ea88900:src/config.py).
    max_plan_tasks: int = 20
    # #038 O2 fix step F (N6): a per-*run* bound alongside max_plan_tasks' per-batch one -- several
    # small batches could otherwise still grow one run's task table without limit.
    max_run_tasks: int = 60
    # #038 O3 C1 (#054 item 5): how long MergeLock waits on a merge.lock held by a *live* owner
    # before raising MergeLockBusy (the close maps it to `awaiting_lock`). A dead owner's lock is
    # reclaimed at once, not waited on.
    merge_lock_wait_sec: float = 30.0
    # #038 O3 C1: the app-owned empty directory `-c core.hooksPath=` points at for git commands
    # run with hooks off (the close's merges). None -> %LOCALAPPDATA%\\ShadowCursor\\git-hooks-off,
    # resolved by worktree.hooks_off_dir(). Must stay empty: a file in it would run as a hook.
    git_hooks_off_dir: str | None = None
    # #038 O3 C2: the close's verify step (plan §4 C step 2) runs `verify_command` in the worker's
    # worktree for at most this long; a timeout is `verify_failed`, and the command's process
    # tree is killed.
    verify_timeout_sec: float = 900.0
    # #038 O3 fix step F (N6): the longest any single git command the worktree module runs may
    # take. On timeout the process tree is killed and the command raises WorktreeError; a merge
    # that times out goes through the same abort path as a failed one.
    git_timeout_sec: float = 120.0
    # #038 O4a (plan Q12): the run's budgets. Each spawn counts against max_spawns_per_run for the
    # run's lifetime (max_workers above is the concurrency cap, a different limit). The wall-clock
    # limit has no timer: spawn refuses past created_at + run_wall_clock_sec (+ any extend_run()).
    max_spawns_per_run: int = 5
    run_wall_clock_sec: float = 3600.0
    # Model turns per worker, carried across re-briefs; at the cap the worker is stopped (source
    # policy). Claude also gets `--max-turns <remaining>` as a backstop (worker.py).
    worker_max_turns: int = 200
    # Off by default; when set and the engine reports usage, crossing it stops the worker like
    # the turn cap does.
    worker_max_tokens: int | None = None
    # Salvaged from b6f3c90 ([N3] review fix): workers do real multi-step coding work (read, edit,
    # run tests, iterate) inside one turn, unlike the frontline's single pointing answer --
    # EngineConfig's own turn_timeout_sec (180s) is tuned for that and is far too short.
    worker_turn_timeout_sec: float = 1800.0
    # deliver(): an idle recipient's notice carries up to this many previews of its unread mail,
    # each cut to this many characters.
    unread_preview_count: int = 3
    unread_preview_chars: int = 160
    # Scheduler.shutdown(): how long to wait for closes in flight before stopping every port.
    shutdown_close_wait_sec: float = 10.0
    # #038 O5a (decision 14): agent tool calls. No call blocks longer than tool_call_hard_cap_sec
    # (AGY ends an MCP call at 180 s): the bridge waits min(spec.timeout_sec + 5, this cap).
    # ask_orchestrator waits ask_timeout_sec for the answer by default, clamped to
    # [ask_timeout_min_sec, ask_timeout_max_sec]; open_chore waits open_chore_wait_sec before
    # answering "pending".
    ask_timeout_sec: float = 120.0
    ask_timeout_min_sec: float = 5.0
    ask_timeout_max_sec: float = 140.0
    tool_call_hard_cap_sec: float = 150.0
    open_chore_wait_sec: float = 60.0
    # #038 O5b (decision 8): AGY's run_command. A command runs at most run_command_timeout_sec
    # (the tool's `timeout_sec` may ask for less), then its process tree is killed; stdout and
    # stderr keep their tails within run_command_output_chars together.
    run_command_timeout_sec: int = 120
    run_command_output_chars: int = 20_000
    # #038 O6 (decisions 8 and 11): the orchestrator's session. RunHost.start_run takes its engine
    # from orchestrator_engine and its repo from target_repo (None: the repo of the app's working
    # directory; #056 replaces this later). An orchestrator turn is a decision turn, not a
    # worker's coding session: its own timeout, longer than any blocking tool (150 s).
    # SHADOW_CURSOR_ORCHESTRATOR_ENGINE and SHADOW_CURSOR_TARGET_REPO override both without a code
    # edit (the live check points the app at a throwaway repo this way), read when the config is
    # built. The engine's value is lower-cased (`AGY` is `agy`); one that names no known engine is
    # kept as given, said plainly in the startup line (main.orchestration_target_text), and every
    # hand-off is refused with the reason.
    orchestrator_engine: str = field(
        default_factory=lambda: (_env_text("SHADOW_CURSOR_ORCHESTRATOR_ENGINE") or "claude").lower())
    # Live check (issue 17, user 2026-09-27): orchestration's own models, per engine and role, apart
    # from the prompt bar's (EngineConfig.claude_model / agy_model, tuned for pointing answers).
    # The orchestrator decides (planning, reviewing, merging); workers write the code. Each can be
    # overridden with the SHADOW_CURSOR_<ROLE>_<ENGINE>_MODEL / _EFFORT variable named here, read
    # when the config is built, to switch models without a code edit.
    orchestrator_claude_model: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL") or "claude-opus-5-5")
    orchestrator_claude_effort: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_EFFORT") or "medium")
    worker_claude_model: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_WORKER_CLAUDE_MODEL") or "claude-sonnet-5-5")
    worker_claude_effort: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_WORKER_CLAUDE_EFFORT") or "medium")
    orchestrator_agy_model: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_ORCHESTRATOR_AGY_MODEL") or "gemini-4-neon-high")
    worker_agy_model: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_WORKER_AGY_MODEL") or "gemini-helium-medium")
    target_repo: str | None = field(default_factory=lambda: _env_text("SHADOW_CURSOR_TARGET_REPO"))
    orchestrator_turn_timeout_sec: float = 900.0
    # #038 O6 fix step F (S2): RunHost's entries (start_run, feed, hand_off, the orchestrator's
    # start and restart) wait for startup() to have run resume(), at most this long, then refuse
    # ("orchestration is still starting"). No agent token exists before resume() has returned.
    startup_wait_sec: float = 30.0
    # #038 O6 (decision 15, plan Q5): the frontline model may hand a turn to the orchestrator by
    # ending its reply with [ELEVATE]. Off by default: then its rules never mention the tag and
    # its replies are never parsed for it. The explicit hand-off (Alt + F1 in the
    # prompt bar) works either way.
    allow_model_elevation: bool = False
    # #038 O7 (decision 20, plan Q6): a notification at urgency attention or urgent is also a tray
    # toast, at most one per this many seconds; the rest are coalesced into the next one
    # (orchestration.toasts.ToastLimiter).
    toast_min_interval_sec: float = 60.0
    # #038 O7 (decisions 2 and 24): the app-wide RunWatcher's poll of orchestration.live_runs
    # (the dashboard, the overlay's pill and the tray toasts all follow the live run through it).
    live_poll_interval_ms: int = 1000


BRIDGE_TOKEN_ENV = "SC_BRIDGE_TOKEN"
BRIDGE_TOKEN_HEADER = "X-Shadow-Token"


def _app_data_dir(*parts: str) -> str:
    """The folder `<LOCALAPPDATA>/ShadowCursor/<parts>` (the user's home when LOCALAPPDATA is
    unset), read when called so a config built later sees the environment as it is then."""
    return os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ShadowCursor", *parts)


def bridge_token_path() -> str:
    """The path `<LOCALAPPDATA>/ShadowCursor/bridge_token`, resolved when called."""
    return _app_data_dir("bridge_token")


def _env_folder_list(name: str) -> tuple[str, ...]:
    """The variable's folders, separated by `;` (a Windows path holds `:`, so not that), each
    trimmed of whitespace and one pair of surrounding double quotes; blank entries are dropped."""
    value = _env_text(name)
    if value is None:
        return ()
    folders = (item.strip().strip('\"').strip() for item in value.split(";"))
    return tuple(folder for folder in folders if folder)


@dataclass
class MiddlemanConfig:
    """The middle-man agent (#063): a resident explainer between the frontline and the
    orchestrator, reading files but with no shell (internal notes section 3.1).

    The engine, the models, the effort and the read roots can be overridden with the
    SHADOW_CURSOR_MIDDLEMAN_* variable named beside each, read when the config is built. The
    engine's value is lower-cased and one that names no known engine is kept as given: the host
    refuses it with the reason. A move to Opus 5.5 is one line here."""
    # SHADOW_CURSOR_MIDDLEMAN_ENABLED=0 turns it off: the HUD then targets the frontline as today.
    enabled: bool = field(default_factory=lambda: _env_flag_default_on("SHADOW_CURSOR_MIDDLEMAN_ENABLED"))
    # SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER=0 stops a frontline answer tagged [DEEPER] from handing the
    # question to the middle-man by itself (#063 MM9, decision 3): the capsule's card then offers it
    # as a click, and the HUD's note says it is available. Only matters while `enabled` is on.
    frontline_auto_deeper: bool = field(
        default_factory=lambda: _env_flag_default_on("SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER"))
    # When on, look works only in a turn whose prompt was sent with a screenshot (context.capture
    # is not None). Off by default; on with SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA=1.
    look_requires_toggle: bool = field(
        default_factory=lambda: _env_flag_default_off("SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA"))
    engine: str = field(
        default_factory=lambda: (_env_text("SHADOW_CURSOR_MIDDLEMAN_ENGINE") or "claude").lower())
    claude_model: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_MIDDLEMAN_CLAUDE_MODEL") or "claude-opus-5-5")
    claude_effort: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_MIDDLEMAN_CLAUDE_EFFORT") or "high")
    agy_model: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL") or "gemini-helium-medium")
    pi_model: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_MIDDLEMAN_PI_MODEL") or "gemma4:31b")
    pi_thinking: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_MIDDLEMAN_PI_THINKING") or "off")
    # The context limit is 120,000 tokens on both engines (user, 2026-10-02), and the summary
    # starts at this fraction of it. MM1 measures and reports the size; acting on it is MM6.
    context_limit_tokens: int = 120_000
    summary_trigger_fraction: float = 0.65
    # The session stops after this long with nothing running or queued; the next prompt starts one.
    idle_stop_sec: float = field(
        default_factory=lambda: _env_float("SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC", 1800.0)
    )
    turn_timeout_sec: float = 600.0
    # How long the host waits for a started session to say it is ready before it gives up on it
    # and fails the prompts waiting for it (no environment override).
    start_timeout_sec: float = 60.0
    # The folders it may read. Empty means the target repo (the orchestration
    # config's target_repo, else the repo of the working directory). SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS
    # replaces it, folders separated by `;`. src/middleman/access.py refuses a root it won't grant.
    read_roots: tuple[str, ...] = field(
        default_factory=lambda: _env_folder_list("SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS"))
    # The session's own working folder (kept otherwise empty) and where each session's raw stream
    # is written, one JSONL file per session.
    workspace_dir: str = field(default_factory=lambda: _app_data_dir("middleman", "workspace"))
    streams_dir: str = field(default_factory=lambda: _app_data_dir("middleman", "streams"))
    elevation_context_chars: int = 20_000
    elevations_dir: str = field(default_factory=lambda: _app_data_dir("middleman", "elevations"))
    # #063 MM11 (decisions 1, 4 and 6): artifacts folder, QuickLook command and artifact caps.
    artifacts_dir: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_MIDDLEMAN_ARTIFACTS_DIR") or _app_data_dir("artifacts")
    )
    quicklook_command: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_QUICKLOOK_COMMAND") or "ql"
    )
    artifact_title_max_chars: int = 120
    artifact_content_max_chars: int = 200_000
    artifact_max_versions: int = 50
    artifact_daily_cap: int = 200
    # #063 MM12 (decision 4): figure cache folder for matplotlib's config and cache.
    figure_cache_dir: str = field(
        default_factory=lambda: _env_text("SHADOW_CURSOR_MIDDLEMAN_FIGURE_CACHE_DIR") or _app_data_dir("cache", "matplotlib")
    )


@dataclass
class CaptureConfig:
    """#031: where the "Always hide from screen capture at startup" setting is saved."""
    settings_path: str = field(default_factory=lambda: _app_data_dir("capture.json"))


# Module-level config singletons: initialized at import time, mutated only on the Qt GUI
# thread at startup / settings apply (SettingsEditor), and read-only from worker threads.
ENGINE_CONFIG = EngineConfig()
HISTORY_CONFIG = HistoryConfig()
BRIDGE_CONFIG = BridgeConfig()
ANIMATION_CONFIG = AnimationConfig()
VISUAL_CONFIG = VisualConfig()
NOCTURNE_PALETTE = NocturnePalette()
CAPSULE_CONFIG = CapsuleConfig()
HUD_CONFIG = HudConfig()
DASHBOARD_CONFIG = DashboardConfig()
ORCHESTRATION_CONFIG = OrchestrationConfig()
MIDDLEMAN_CONFIG = MiddlemanConfig()
CAPTURE_CONFIG = CaptureConfig()
