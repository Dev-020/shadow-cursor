import pytest
import src.focus_tracker as focus_tracker_module
import src.transcript as transcript_module
from src.focus_tracker import FocusTracker, give_focus_back, restore_target

def test_restore_target_logic():
    own = {100, 101}
    ext_a = 200
    ext_b = 300

    # Case 1: Current FG is external. Do NOT steal focus.
    assert restore_target(ext_a, own, ext_b) is None
    
    # Case 2: Current FG is our own. Restore last external.
    assert restore_target(100, own, ext_a) == ext_a
    
    # Case 3: Current FG is our own, but no last external known.
    assert restore_target(100, own, None) is None
    
    # Case 4: Current FG is our own, but last external is also our own (should not happen but check).
    assert restore_target(100, own, 101) is None

    # Case 5: Current FG is external, but widget holds active UI focus.
    assert restore_target(ext_a, own, ext_b, has_focus=True) == ext_b

def test_focus_tracker_filtering():
    own_hwnds = {100, 101}
    def provider(): return own_hwnds
    
    tracker = FocusTracker(provider, disabled=True)
    
    # Simulate External A foreground
    tracker.on_foreground_changed(200)
    assert tracker.last_external_hwnd == 200
    
    # Simulate Shadow Cursor foreground
    tracker.on_foreground_changed(100)
    assert tracker.last_external_hwnd == 200 # Should remain External A
    
    # Simulate External B foreground
    tracker.on_foreground_changed(300)
    assert tracker.last_external_hwnd == 300
    
    # Simulate Shadow Cursor foreground again
    tracker.on_foreground_changed(101)
    assert tracker.last_external_hwnd == 300 # Should remain External B

def test_focus_tracker_lifecycle_disabled():
    # Test that start/stop don't crash when disabled
    tracker = FocusTracker(lambda: [], disabled=True)
    tracker.start()
    assert tracker._hook is None
    tracker.stop()
    assert tracker._hook is None

def test_scenario_flow():
    own = {100}
    def provider(): return own
    tracker = FocusTracker(provider, disabled=True)
    
    # Sequence: Ext A -> Shadow -> Ext B -> Shadow
    tracker.on_foreground_changed(200) # Ext A
    tracker.on_foreground_changed(100) # Shadow
    tracker.on_foreground_changed(300) # Ext B
    tracker.on_foreground_changed(100) # Shadow
    
    assert tracker.last_external_hwnd == 300
    
    # Now use restore_target to decide
    target = restore_target(
        current_fg=100, 
        own_hwnds=set(provider()), 
        last_external=tracker.last_external_hwnd
    )
    assert target == 300


class _FakeWin32:
    """Fake win32gui for testing give_focus_back without touching real desktop focus."""

    def __init__(self, fg=100, *, get_fg_exc=None, set_fg_exc=None):
        self.fg = fg
        self.get_fg_exc = get_fg_exc
        self.set_fg_exc = set_fg_exc
        self.set_fg_calls = []

    def GetForegroundWindow(self):
        if self.get_fg_exc is not None:
            raise self.get_fg_exc
        return self.fg

    def SetForegroundWindow(self, hwnd):
        self.set_fg_calls.append(hwnd)
        if self.set_fg_exc is not None:
            raise self.set_fg_exc


def test_give_focus_back_restores_when_we_have_focus(monkeypatch):
    tracker = FocusTracker(lambda: {100}, disabled=True)
    tracker.last_external_hwnd = 200
    monkeypatch.setattr(focus_tracker_module, "_GLOBAL_TRACKER", tracker)
    fake = _FakeWin32(fg=100)
    monkeypatch.setattr(focus_tracker_module, "win32gui", fake)

    give_focus_back({100, 101}, previous_hwnd=300, had_focus=True)
    assert fake.set_fg_calls == [200]


def test_give_focus_back_falls_back_to_previous_hwnd_when_tracker_empty(monkeypatch):
    tracker = FocusTracker(lambda: {100}, disabled=True)
    monkeypatch.setattr(focus_tracker_module, "_GLOBAL_TRACKER", tracker)
    fake = _FakeWin32(fg=100)
    monkeypatch.setattr(focus_tracker_module, "win32gui", fake)

    give_focus_back({100}, previous_hwnd=300, had_focus=False)
    assert fake.set_fg_calls == [300]


def test_give_focus_back_skips_when_we_do_not_have_focus(monkeypatch):
    tracker = FocusTracker(lambda: {100}, disabled=True)
    tracker.last_external_hwnd = 200
    monkeypatch.setattr(focus_tracker_module, "_GLOBAL_TRACKER", tracker)
    fake = _FakeWin32(fg=500)  # external window already owns foreground
    monkeypatch.setattr(focus_tracker_module, "win32gui", fake)

    give_focus_back({100, 101}, previous_hwnd=300, had_focus=False)
    assert fake.set_fg_calls == []


def test_give_focus_back_failed_get_foreground_counts_as_zero(monkeypatch):
    tracker = FocusTracker(lambda: {100}, disabled=True)
    tracker.last_external_hwnd = 200
    monkeypatch.setattr(focus_tracker_module, "_GLOBAL_TRACKER", tracker)
    fake = _FakeWin32(get_fg_exc=RuntimeError("no fg"))
    monkeypatch.setattr(focus_tracker_module, "win32gui", fake)

    logged = []
    monkeypatch.setattr(transcript_module, "_logged_failures", set())
    monkeypatch.setattr(transcript_module, "log", logged.append)

    # With had_focus=False and cur_fg=0 (not in own_hwnds), restore_target returns None.
    give_focus_back({100}, previous_hwnd=300, had_focus=False)
    assert fake.set_fg_calls == []
    assert len(logged) == 1
    assert "RuntimeError" in logged[0]

    # With had_focus=True and cur_fg=0, restore_target still returns last_external_hwnd.
    give_focus_back({100}, previous_hwnd=300, had_focus=True)
    assert fake.set_fg_calls == [200]
    assert len(logged) == 1


def test_give_focus_back_failed_set_foreground_logged_once_and_never_retried(monkeypatch):
    tracker = FocusTracker(lambda: {100}, disabled=True)
    tracker.last_external_hwnd = 200
    monkeypatch.setattr(focus_tracker_module, "_GLOBAL_TRACKER", tracker)
    fake = _FakeWin32(fg=100, set_fg_exc=PermissionError("denied"))
    monkeypatch.setattr(focus_tracker_module, "win32gui", fake)

    logged = []
    monkeypatch.setattr(transcript_module, "_logged_failures", set())
    monkeypatch.setattr(transcript_module, "log", logged.append)

    give_focus_back({100}, previous_hwnd=300, had_focus=True)
    assert fake.set_fg_calls == [200]
    assert len(logged) == 1
    assert "PermissionError" in logged[0]

    # A second failure with the same exception type is called once (never retried) and not logged again.
    give_focus_back({100}, previous_hwnd=300, had_focus=True)
    assert fake.set_fg_calls == [200, 200]
    assert len(logged) == 1
