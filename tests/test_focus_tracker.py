import pytest
from src.focus_tracker import FocusTracker, restore_target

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
