"""
Step 3 (H1): `PromptBarWindow` writes live prompt turns and updates into `self.thread`
(`Conversations.thread("frontline")`) and shares `exchange_id` with `ConversationStore` (#062).
"""

import os
import queue
import sys
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtWidgets import QApplication

import src.prompt_bar as prompt_bar_module
from src import conversation_store as store
from src.cli_session import EnginePool, TurnContext
from src.config import ENGINE_CONFIG, HISTORY_CONFIG
from src.conversation import Conversations, part_label
from src.orchestration import ledger
from src.pointing import ScreenCapture
from src.prompt_bar import PromptBarWindow, capture_for_engine
from src.transcript import TranscriptRecorder

from test_agy_session import FakeAgySession
from test_claude_session import FakeClaudeSession
from test_prompt_bar_transcript import Bar


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def bar(app, tmp_path, monkeypatch):
    made = Bar(app, tmp_path, monkeypatch)
    yield made
    made.close()


@pytest.mark.medium
def test_capsule_turn_updates_thread_status_and_ends_answered_shown_on_card(bar):
    thread = bar.window.thread
    snapshots = []

    def _capture_snapshot(ex_id: str) -> None:
        ex = thread.get(ex_id)
        if ex is not None:
            snapshots.append((ex.state, ex.status, len(ex.parts)))

    thread.exchange_added.connect(_capture_snapshot)
    thread.exchange_updated.connect(_capture_snapshot)

    bar.ask("where is save", engine="agy")
    bar.wait_for_records(1)

    assert len(thread.exchanges) == 1
    ex = thread.exchanges[0]
    assert ex.target == "frontline"
    assert ex.engine == "agy"
    assert ex.prompt == "where is save"
    assert ex.surface == "capsule"
    assert ex.has_screenshot is True
    assert ex.state == "answered"
    assert ex.status == ""
    assert ex.started_at is not None

    # Status was updated while the turn ran (queued -> Thinking... -> Looking at your screen... -> answered)
    assert snapshots[0] == ("queued", "", 0)
    running_statuses = [status for state, status, _ in snapshots if state == "running"]
    assert "Thinking..." in running_statuses
    assert "Looking at your screen..." in running_statuses
    assert snapshots[-1] == ("answered", "", 1)

    assert len(ex.parts) == 1
    part = ex.parts[0]
    assert part.kind == "reply"
    assert part.form == "short"
    assert part.shown_on == "card"
    assert part.text == "echo: where is save"
    assert part.note == ""
    assert part.duration_sec is not None and part.duration_sec >= 0
    assert part_label(part) == "Short · Frontline · shown on card"


@pytest.mark.medium
def test_error_turn_and_discarded_queued_turn_update_thread(bar):
    thread = bar.window.thread

    # 1. Error turn on claude
    bar.ask("error", engine="claude")
    bar.wait_for_records(1)

    assert len(thread.exchanges) == 1
    err_ex = thread.exchanges[0]
    assert err_ex.prompt == "error"
    assert err_ex.state == "error"
    assert err_ex.status == ""
    assert len(err_ex.parts) == 1
    assert err_ex.parts[0].kind == "error"
    assert err_ex.parts[0].text == "API Error: overloaded"
    assert err_ex.parts[0].shown_on == "card"
    assert part_label(err_ex.parts[0]) == "Error · Frontline"

    # 2. Running turn cancelled + queued turn discarded on agy
    bar.ask("hang", engine="agy")
    assert bar.wait_until(lambda: len(thread.exchanges) >= 2 and thread.exchanges[1].state == "running", timeout=2.0)
    bar.ask("queued", engine="agy")
    bar.settle(0.2)

    assert len(thread.exchanges) == 3
    running_ex, queued_ex = thread.exchanges[1], thread.exchanges[2]
    assert running_ex.state == "running"
    assert queued_ex.state == "queued"

    bar.window.cancel_prompts()
    bar.wait_for_records(3)

    assert running_ex.state == "cancelled"
    assert running_ex.status == ""
    assert len(running_ex.parts) == 1
    assert running_ex.parts[0].kind == "error"
    assert running_ex.parts[0].text == "Cancelled."

    assert queued_ex.state == "cancelled"
    assert queued_ex.status == ""
    assert len(queued_ex.parts) == 1
    assert queued_ex.parts[0].kind == "error"
    assert queued_ex.parts[0].text == "Cancelled while queued."


@pytest.mark.medium
def test_tags_only_reply_sets_note_and_none_context_is_skipped(bar, tmp_path, monkeypatch):
    thread = bar.window.thread
    cap = ScreenCapture(str(tmp_path / "cap.jpg"), 1000, 1000, 0, 0, 1000, 1000)
    ctx = TurnContext(prompt="point only", capture=cap, surface="capsule")

    thread.add_prompt(ctx, "claude")
    bar.window._on_turn_started("claude", ctx)
    bar.window._on_engine_done("claude", "[POINT:250,500:Save button]", ctx)

    ex = thread.get(ctx.exchange_id)
    assert ex is not None
    assert ex.state == "answered"
    assert len(ex.parts) == 1
    assert ex.parts[0].text == ""
    assert ex.parts[0].note == 'point (250, 500) "Save button"'

    # A None context is skipped by every handler
    bar.window._on_turn_started("claude", None)
    bar.window._on_engine_done("claude", "Ignored [POINT:none]", None)
    bar.window._on_engine_error("claude", "Ignored error", None)
    bar.window._on_turn_discarded("claude", None)
    assert len(thread.exchanges) == 1

    # capture_for_engine routes by engine_key
    seen_dirs = []

    def _record_dir(out_dir, **kwargs):
        seen_dirs.append(out_dir)
        return cap

    monkeypatch.setattr(prompt_bar_module, "capture_cursor_monitor_to_file", _record_dir)
    assert capture_for_engine("claude") is cap
    assert capture_for_engine("agy") is cap
    assert capture_for_engine("hermes") is cap
    assert seen_dirs == [
        prompt_bar_module.ENGINE_CONFIG.claude_workspace_dir,
        prompt_bar_module.ENGINE_CONFIG.workspace_dir,
        prompt_bar_module.ENGINE_CONFIG.hermes_workspace_dir,
    ]


@pytest.mark.medium
def test_store_exchange_id_matches_thread_and_hud_surface_sets_shown_on_panel(
    app, tmp_path, monkeypatch
):
    runs_root = tmp_path / "runs"
    history = replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
    )
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()

    config = replace(
        ENGINE_CONFIG,
        workspace_dir=str(tmp_path / "agy"),
        claude_workspace_dir=str(tmp_path / "claude"),
        profiles_dir=str(tmp_path / "engines"),
    )
    pool = EnginePool()
    pool.engines["claude"] = FakeClaudeSession(pool.signals, config)
    pool.engines["agy"] = FakeAgySession(pool.signals, config)
    commands = queue.Queue()
    conversations = Conversations()
    window = PromptBarWindow(
        pool,
        commands,
        recorder=TranscriptRecorder(history, store=cs),
        conversations=conversations,
    )
    assert window.thread is conversations.timeline()

    def _fake_capture(out_dir, **kwargs):
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"screen-{int(time.time() * 1000)}.jpg")
        with open(path, "wb") as f:
            f.write(b"jpeg-bytes")
        return ScreenCapture(path, 1280, 800, 0, 0, 2560, 1600)

    monkeypatch.setattr(prompt_bar_module, "capture_cursor_monitor_to_file", _fake_capture)

    emitted = []
    window.turn_recorded.connect(emitted.append)

    def _wait_emitted(count, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            app.processEvents()
            if len(emitted) >= count:
                break
            time.sleep(0.01)
        app.processEvents()
        assert len(emitted) == count

    try:
        # 1. Capsule turn via submit_prompt
        window.input_box.setText("where is save")
        window.submit_prompt()
        _wait_emitted(1)

        # 2. HUD turn via TurnContext(surface="hud") through the thread + engine + ConversationStore
        hud_ctx = TurnContext(
            prompt="explain this formula",
            capture=_fake_capture(config.claude_workspace_dir),
            surface="hud",
        )
        window.thread.add_prompt(hud_ctx, "claude")
        pool.send_prompt(hud_ctx)
        _wait_emitted(2)

        assert cs.flush() is True

        assert len(window.thread.exchanges) == 2
        capsule_thread_ex, hud_thread_ex = window.thread.exchanges

        assert capsule_thread_ex.state == "answered"
        assert capsule_thread_ex.parts[0].shown_on == "card"
        assert part_label(capsule_thread_ex.parts[0]) == "Short · Frontline · shown on card"

        assert hud_thread_ex.state == "answered"
        assert hud_thread_ex.parts[0].shown_on == "panel"
        assert part_label(hud_thread_ex.parts[0]) == "Short · Frontline · shown in panel"

        stored_exchanges = store.exchanges(role="frontline", runs_root=runs_root)
        assert len(stored_exchanges) == 2
        capsule_store_ex, hud_store_ex = stored_exchanges

        assert capsule_store_ex.exchange_id == capsule_thread_ex.exchange_id
        assert capsule_store_ex.prompt.surface == "capsule"
        assert capsule_store_ex.entries[0].shown_on == "card"

        assert hud_store_ex.exchange_id == hud_thread_ex.exchange_id
        assert hud_store_ex.prompt.surface == "hud"
        assert hud_store_ex.entries[0].shown_on == "panel"
    finally:
        window.response_card.dismiss()
        pool.shutdown()
        cs.stop()
        ledger.close_connections(runs_root)


# ---------------------------------------------------------------------------
# Step 4 (H4): Screenshot toggle on capsule, Hermes no-capture, and pointing
# ---------------------------------------------------------------------------


def test_screenshot_default_values():
    from src.prompt_bar import SCREENSHOT_DEFAULTS, screenshot_default

    assert SCREENSHOT_DEFAULTS == {"frontline": True, "middleman": False}  # #063 MM3 added "middleman"
    assert screenshot_default("hud", "middleman") is False
    assert screenshot_default("capsule", "middleman") is True  # the capsule always goes to the frontline
    assert screenshot_default("capsule") is True
    assert screenshot_default("capsule", "frontline") is True
    assert screenshot_default("hud", "frontline") is True
    assert screenshot_default("hud", "unknown_target") is True
    assert screenshot_default("capsule", "unknown_target") is True


@pytest.mark.medium
def test_capsule_ctrl_shift_s_flips_camera_button_and_other_modifiers_do_not(bar):
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QKeyEvent
    from src.prompt_bar import is_screenshot_toggle_key

    window = bar.window
    assert window.camera_btn.isChecked() is True
    assert window.camera_btn.toolTip() == "Screenshot on (Ctrl+Shift+S)"

    # Direct helper checks
    assert is_screenshot_toggle_key(
        Qt.Key.Key_S,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    ) is True
    assert is_screenshot_toggle_key(
        Qt.Key.Key_S,
        Qt.KeyboardModifier.ControlModifier
        | Qt.KeyboardModifier.ShiftModifier
        | Qt.KeyboardModifier.KeypadModifier,
    ) is True
    assert is_screenshot_toggle_key(Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier) is False
    assert is_screenshot_toggle_key(Qt.Key.Key_S, Qt.KeyboardModifier.ShiftModifier) is False
    assert is_screenshot_toggle_key(
        Qt.Key.Key_S,
        Qt.KeyboardModifier.ControlModifier
        | Qt.KeyboardModifier.ShiftModifier
        | Qt.KeyboardModifier.AltModifier,
    ) is False
    assert is_screenshot_toggle_key(
        Qt.Key.Key_A,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    ) is False

    # Ctrl+Shift+S on input_box flips camera_btn off
    ev_toggle = QKeyEvent(
        QKeyEvent.Type.KeyPress,
        Qt.Key.Key_S,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )
    window.input_box.keyPressEvent(ev_toggle)
    assert window.camera_btn.isChecked() is False
    assert window.camera_btn.toolTip() == "Screenshot off (Ctrl+Shift+S)"

    # Ctrl+S, Shift+S, and Ctrl+Shift+Alt+S do not flip it
    for mods in (
        Qt.KeyboardModifier.ControlModifier,
        Qt.KeyboardModifier.ShiftModifier,
        Qt.KeyboardModifier.ControlModifier
        | Qt.KeyboardModifier.ShiftModifier
        | Qt.KeyboardModifier.AltModifier,
    ):
        ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_S, mods)
        window.input_box.keyPressEvent(ev)
        assert window.camera_btn.isChecked() is False
        window.keyPressEvent(ev)
        assert window.camera_btn.isChecked() is False

    # Ctrl+Shift+S on PromptBarWindow flips camera_btn back on
    ev_toggle_win = QKeyEvent(
        QKeyEvent.Type.KeyPress,
        Qt.Key.Key_S,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )
    window.keyPressEvent(ev_toggle_win)
    assert window.camera_btn.isChecked() is True
    assert window.camera_btn.toolTip() == "Screenshot on (Ctrl+Shift+S)"


@pytest.mark.medium
def test_capsule_camera_off_skips_capture_stores_none_and_resets_toggle(
    app, tmp_path, monkeypatch
):
    runs_root = tmp_path / "runs"
    history = replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
    )
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()

    config = replace(
        ENGINE_CONFIG,
        workspace_dir=str(tmp_path / "agy"),
        claude_workspace_dir=str(tmp_path / "claude"),
        profiles_dir=str(tmp_path / "engines"),
    )
    pool = EnginePool()
    pool.engines["claude"] = FakeClaudeSession(pool.signals, config)
    pool.engines["agy"] = FakeAgySession(pool.signals, config)
    commands = queue.Queue()
    conversations = Conversations()
    window = PromptBarWindow(
        pool,
        commands,
        recorder=TranscriptRecorder(history, store=cs),
        conversations=conversations,
    )

    capture_calls = {"count": 0}

    def _counted_capture(engine_key: str):
        capture_calls["count"] += 1
        return ScreenCapture(str(tmp_path / "should_not_exist.jpg"), 100, 100, 0, 0, 100, 100)

    monkeypatch.setattr(prompt_bar_module, "capture_for_engine", _counted_capture)
    monkeypatch.setattr(
        prompt_bar_module,
        "capture_cursor_monitor_to_file",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not capture screen")),
    )

    sent_contexts = []
    real_send_prompt = pool.send_prompt

    def _spy_send_prompt(ctx: TurnContext):
        sent_contexts.append(ctx)
        return real_send_prompt(ctx)

    monkeypatch.setattr(pool, "send_prompt", _spy_send_prompt)

    emitted = []
    window.turn_recorded.connect(emitted.append)

    try:
        # Toggle off, then hide and re-show capsule without sending -> stays off
        window.toggle_screenshot()
        assert window.camera_btn.isChecked() is False
        window.hide_bar(restore_focus=False)
        assert window.camera_btn.isChecked() is False

        # Submit with camera off
        window.input_box.setText("what is 2 + 2")
        window.submit_prompt()

        # Toggle resets immediately to True after submit
        assert window.camera_btn.isChecked() is True
        assert window.camera_btn.toolTip() == "Screenshot on (Ctrl+Shift+S)"

        deadline = time.time() + 15.0
        while time.time() < deadline:
            app.processEvents()
            if len(emitted) >= 1:
                break
            time.sleep(0.01)
        app.processEvents()
        assert len(emitted) == 1
        assert cs.flush() is True

        # capture_for_engine was never called and engine received capture=None
        assert capture_calls["count"] == 0
        assert len(sent_contexts) == 1
        assert sent_contexts[0].capture is None

        # Thread exchange has has_screenshot is False
        assert len(window.thread.exchanges) == 1
        ex = window.thread.exchanges[0]
        assert ex.has_screenshot is False
        assert ex.state == "answered"

        # ConversationStore prompt entry has screenshot_path is None
        stored = store.exchanges(role="frontline", runs_root=runs_root)
        assert len(stored) == 1
        assert stored[0].prompt.screenshot_path is None
    finally:
        window.response_card.dismiss()
        pool.shutdown()
        cs.stop()
        ledger.close_connections(runs_root)


@pytest.mark.medium
def test_capsule_hand_off_with_camera_off_passes_none_captures_nothing_and_resets_toggle(
    bar, monkeypatch
):
    window = bar.window
    window.run_host = object()
    capture_calls = {"count": 0}

    def _counted_capture(engine_key: str):
        capture_calls["count"] += 1
        return ScreenCapture("cap.jpg", 100, 100, 0, 0, 100, 100)

    monkeypatch.setattr(prompt_bar_module, "capture_for_engine", _counted_capture)

    started = []
    monkeypatch.setattr(
        window,
        "_start_hand_off",
        lambda prompt, capture: started.append((prompt, capture)),
    )

    window.toggle_screenshot()
    assert window.camera_btn.isChecked() is False

    window.input_box.setText("refactor the module")
    window.hand_off_prompt()

    assert capture_calls["count"] == 0
    assert started == [("refactor the module", None)]
    assert window.camera_btn.isChecked() is True
    assert window.camera_btn.toolTip() == "Screenshot on (Ctrl+Shift+S)"


@pytest.mark.medium
def test_capsule_hand_off_without_run_host_preserves_remembered_text_and_camera_toggle(bar):
    from src.prompt_bar import HANDOFF_UNAVAILABLE

    window = bar.window
    window.run_host = None

    window.show_bar()
    window.toggle_screenshot()
    assert window.camera_btn.isChecked() is False

    window.input_box.setText("refactor the parser")
    window.hand_off_prompt()

    assert window.response_card.body_text() == HANDOFF_UNAVAILABLE
    assert window.remembered_text == "refactor the parser"
    assert window.camera_btn.isChecked() is False
    assert window.camera_btn.toolTip() == "Screenshot off (Ctrl+Shift+S)"


@pytest.mark.medium
def test_hermes_turn_command_and_prompt_with_and_without_capture(tmp_path):
    from src.cli_session import (
        CliTurn,
        EngineSignals,
        HermesSession,
    )
    from src.pointing import HERMES_POINTING_RULES

    config = replace(
        ENGINE_CONFIG,
        hermes_workspace_dir=str(tmp_path / "hermes"),
        profiles_dir=str(tmp_path / "engines"),
    )
    session = HermesSession(EngineSignals(), config)
    session.current_session_id = "hermes-sess-1"

    # 1. Without capture (capture=None)
    ctx_no_cap = TurnContext(prompt="pure text question", capture=None, surface="hud")
    turn_no_cap = CliTurn(context=ctx_no_cap)
    prompt_no_cap = session._build_turn_prompt(turn_no_cap)
    cmd_no_cap = session._build_turn_command(turn_no_cap)

    no_shot_line = "No screenshot is available for this question. End with [POINT:none]."
    assert no_shot_line in prompt_no_cap
    assert prompt_no_cap.index(HERMES_POINTING_RULES) < prompt_no_cap.index(no_shot_line)
    assert prompt_no_cap.index(no_shot_line) < prompt_no_cap.index("User question: pure text question")
    assert "--image" not in cmd_no_cap
    q_idx = cmd_no_cap.index("-q")
    assert cmd_no_cap[q_idx + 1] == prompt_no_cap

    # 2. With capture
    cap_path = str(tmp_path / "shot.jpg")
    cap = ScreenCapture(cap_path, 1280, 800, 0, 0, 1920, 1080)
    ctx_cap = TurnContext(prompt="where is the button", capture=cap, surface="capsule")
    turn_cap = CliTurn(context=ctx_cap)
    prompt_cap = session._build_turn_prompt(turn_cap)
    cmd_cap = session._build_turn_command(turn_cap)

    assert no_shot_line not in prompt_cap
    assert HERMES_POINTING_RULES in prompt_cap
    assert "User question: where is the button" in prompt_cap
    assert "--image" in cmd_cap
    img_idx = cmd_cap.index("--image")
    assert cmd_cap[img_idx + 1] == cap_path


@pytest.mark.medium
def test_point_reply_without_capture_produces_no_overlay_pointing_command(bar):
    from src.pointing import build_overlay_commands, parse_reply_tags

    # 1. Direct build_overlay_commands check with capture=None
    tags = parse_reply_tags(
        "Look here [POINT:500,500:Center] [MARKER:100,200:1. First] [HIGHLIGHT:10,10,200,200:Box]"
    )
    assert tags.point is not None
    assert len(tags.markers) == 1
    assert len(tags.highlights) == 1
    assert build_overlay_commands(tags, None, 10.0, 4.0) == []

    # 2. End-to-end through PromptBarWindow._on_engine_done with capture=None
    bar.queued_commands()  # drain any prior commands
    ctx = TurnContext(prompt="try pointing without screenshot", capture=None, surface="capsule")
    bar.window.thread.add_prompt(ctx, "claude")
    bar.window._on_turn_started("claude", ctx)
    bar.window._on_engine_done(
        "claude",
        "Here is my answer [POINT:400,600:Target]",
        ctx,
    )

    cmds = bar.queued_commands()
    assert not any(c.get("action") in ("cursor", "cursors", "highlight", "shapes") for c in cmds)



@pytest.mark.medium
def test_a_middleman_exchange_does_not_change_the_capsules_turn_surface(bar, monkeypatch):
    """#063 MM3: the controller adds the middle-man's HUD exchanges to the same timeline; they
    aren't the frontline's turns, so the prompt bar must not take their surface."""
    window = bar.window
    monkeypatch.setattr(bar.pool, "send_prompt", lambda context: None)
    monkeypatch.setattr(bar.pool, "is_busy", lambda: True)
    window.input_box.setText("where is save")
    window.submit_prompt()
    assert window.turn_surface == "capsule" and window.turn_started_at is None

    window.thread.add_prompt(TurnContext(prompt="explain", surface="hud"), "claude", target="middleman")
    assert window.turn_surface == "capsule"

    # a frontline HUD exchange still sets it, as before
    window.thread.add_prompt(TurnContext(prompt="frontline hud", surface="hud"), "claude", target="frontline")
    assert window.turn_surface == "hud"


@pytest.mark.medium
def test_frontline_drawings_are_one_owned_shapes_command_per_lifetime(bar, tmp_path):
    """#082 P2: the tags of a reply become shapes commands stamped `frontline`, in order, and the
    thread's note for a tags-only reply counts the shapes."""
    bar.queued_commands()
    cap = ScreenCapture(str(tmp_path / "cap.jpg"), 1000, 1000, 0, 0, 1000, 1000)
    ctx = TurnContext(prompt="mark things", capture=cap, surface="capsule")
    bar.window.thread.add_prompt(ctx, "claude")
    bar.window._on_turn_started("claude", ctx)
    bar.window._on_engine_done(
        "claude",
        '[MARKER:100,100:a] [NOTE at=200,300 text="Look [here]" for=40] [HIGHLIGHT box=0,0,50,60] [POINT:5,6:p]',
        ctx,
    )
    cmds = bar.queued_commands()
    assert [c["action"] for c in cmds] == ["shapes", "shapes", "cursor"]
    assert [c["owner"] for c in cmds] == ["frontline"] * 3
    assert [s["kind"] for s in cmds[0]["shapes"]] == ["marker", "highlight"] and cmds[0]["clear_existing"] is True
    assert cmds[1]["shapes"] == [{"kind": "note", "x": 200, "y": 300, "text": "Look [here]", "style": "auto"}]
    assert cmds[1]["clear_existing"] is False and cmds[1]["duration"] == 40
    assert bar.window.thread.get(ctx.exchange_id).parts[0].note == '2 shape(s), 1 shape(s), point (5, 6) "p"'
