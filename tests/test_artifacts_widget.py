import os
import time
from datetime import datetime, timezone
import pytest
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtWidgets import QApplication

from src.artifacts_widget import ArtifactsWidget, ElidingLabel
from src.middleman.artifacts import ArtifactStore
from src.dashboard import DashboardCanvas

pytestmark = pytest.mark.medium

@pytest.fixture(autouse=True)
def ensure_app():
    if not QApplication.instance():
        app = QApplication([])
        yield app
        app.quit()
    else:
        yield QApplication.instance()

def settle(app, timeout=0.1):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)

def fake_runner(func):
    func()

def test_artifacts_widget_no_store():
    widget = ArtifactsWidget(runner=fake_runner)
    assert widget.widget_id == "artifacts"
    assert widget.widget_display_name == "Artifacts"
    assert "No artifacts yet." in widget.empty_lbl.text()
    assert widget.preview_stack.currentIndex() == 0

def test_artifacts_widget_day_grouping(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    import src.artifacts_widget as aw
    monkeypatch.setattr(aw.ArtifactsWidget, "_now", lambda self: datetime(2026, 10, 9, 12, 0, 0, tzinfo=timezone.utc).astimezone())
    
    # 2026-10-09 is Today
    # 2026-10-08 is Yesterday
    # 2026-10-05 is Mon 05 Oct
    with monkeypatch.context() as m:
        m.setattr(store, "create", lambda *args, **kwargs: None)
        # We will mock list
        class FakeRec:
            def __init__(self, t, i, d, k, v=1):
                self.title = t
                self.artifact_id = i
                self.created_at = d
                self.kind = k
                self.version = v
        
        items = [
            FakeRec("T1", "1", "2026-10-09T10:00:00Z", "document"),
            FakeRec("T2", "2", "2026-10-08T10:00:00Z", "figure"),
            FakeRec("T3", "3", "2026-10-05T10:00:00Z", "document"),
        ]
        
        m.setattr(store, "list", lambda limit: items)
        
        widget = ArtifactsWidget(store=store, runner=fake_runner)
        widget.refresh()
        settle(QApplication.instance(), 0.05)
        
        # Headers should be Today, Yesterday, Mon 05 Oct
        count = widget.list_widget.count()
        assert count == 6 # 3 headers + 3 items
        
        h1 = widget.list_widget.itemWidget(widget.list_widget.item(0)).text()
        assert h1 == "Today"
        h2 = widget.list_widget.itemWidget(widget.list_widget.item(2)).text()
        assert h2 == "Yesterday"
        h3 = widget.list_widget.itemWidget(widget.list_widget.item(4)).text()
        assert "05 Oct" in h3

def test_artifacts_widget_eliding_title_no_min_width():
    label = ElidingLabel("A very long title that should be elided because it is longer than the allowed width.")
    assert label.minimumSizeHint().width() == 10

def test_artifacts_widget_refresh_keeps_selection(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    
    class FakeRec:
        def __init__(self, t, i, d, k, v=1):
            self.title = t
            self.artifact_id = i
            self.created_at = d
            self.kind = k
            self.version = v
            self.path = str(tmp_path / f"{i}.md")
            
    items = [
        FakeRec("T1", "1", "2026-10-09T10:00:00Z", "document"),
        FakeRec("T2", "2", "2026-10-08T10:00:00Z", "figure"),
    ]
    monkeypatch.setattr(store, "list", lambda limit: items)
    monkeypatch.setattr(store, "versions", lambda aid: [items[0]] if aid == "1" else [items[1]])
    
    widget = ArtifactsWidget(store=store, runner=fake_runner)
    widget.refresh()
    settle(QApplication.instance(), 0.05)
    
    widget.list_widget.setCurrentRow(3) # T2
    assert widget._current_selection == "2"
    
    widget.refresh()
    settle(QApplication.instance(), 0.05)
    
    assert widget._current_selection == "2"

def test_artifacts_widget_version_stepping(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    
    class FakeRec:
        def __init__(self, t, i, d, k, v=1):
            self.title = t
            self.artifact_id = i
            self.created_at = d
            self.kind = k
            self.version = v
            self.path = str(tmp_path / f"{i}.md")
            
    items = [
        FakeRec("T1", "1", "2026-10-09T10:00:00Z", "document", 3),
    ]
    versions = [
        FakeRec("T1", "1", "2026-10-09T10:00:00Z", "document", 1),
        FakeRec("T1", "1", "2026-10-09T10:00:00Z", "document", 2),
        FakeRec("T1", "1", "2026-10-09T10:00:00Z", "document", 3),
    ]
    monkeypatch.setattr(store, "list", lambda limit: items)
    monkeypatch.setattr(store, "versions", lambda aid: versions)
    
    widget = ArtifactsWidget(store=store, runner=fake_runner)
    widget.refresh()
    settle(QApplication.instance(), 0.05)
    
    # 3 versions
    assert not widget.stepper_container.isHidden()
    assert widget.version_lbl.text() == "v3 of 3"
    assert widget.next_btn.isEnabled() == False
    assert widget.prev_btn.isEnabled() == True
    
    widget._on_prev_version()
    assert widget.version_lbl.text() == "v2 of 3"
    assert widget.next_btn.isEnabled() == True
    assert widget.prev_btn.isEnabled() == True
    
    widget._on_prev_version()
    assert widget.version_lbl.text() == "v1 of 3"
    assert widget.next_btn.isEnabled() == True
    assert widget.prev_btn.isEnabled() == False

def test_artifacts_widget_late_result_dropped(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    widget = ArtifactsWidget(store=store, runner=fake_runner)
    widget._current_selection = "old"
    
    # Simulate late arrival for "new"
    widget._on_versions_loaded("new", [])
    assert widget.preview_stack.currentIndex() == 0

def test_artifacts_widget_open_requested(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    class FakeRec:
        def __init__(self, t, i, d, k, v=1):
            self.title = t
            self.artifact_id = i
            self.created_at = d
            self.kind = k
            self.version = v
            self.path = str(tmp_path / f"{i}.md")
    
    widget = ArtifactsWidget(store=store, runner=fake_runner)
    widget._versions = [FakeRec("T1", "1", "d", "document", 1)]
    widget._current_version_index = 0
    
    opened = []
    widget.open_requested.connect(lambda aid, ver: opened.append((aid, ver)))
    widget._on_open_clicked()
    
    assert opened == [("1", 1)]

def test_artifacts_widget_save_as(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    class FakeRec:
        def __init__(self, t, i, d, k, v=1):
            self.title = t
            self.artifact_id = i
            self.created_at = d
            self.kind = k
            self.version = v
            self.path = str(tmp_path / f"{i}.md")
            
    widget = ArtifactsWidget(store=store, runner=fake_runner)
    widget._versions = [FakeRec("T1", "1", "d", "document", 1)]
    widget._current_version_index = 0
    
    # Inject dialog
    import src.artifacts_widget as aw
    monkeypatch.setattr(aw.QFileDialog, "getSaveFileName", lambda *args: (str(tmp_path / "save.md"), ""))
    
    saved = []
    monkeypatch.setattr("src.middleman.artifacts.save_version", lambda s, a, v, p: saved.append(True) or {"ok": True})
    
    widget._on_save_clicked()
    settle(QApplication.instance(), 0.05)
    assert len(saved) == 1
    assert not widget.status_line.isHidden()
    assert "Saved" in widget.status_line.text()

def test_artifacts_widget_canvas_integration(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    canvas = DashboardCanvas(artifacts=store, demo=True)
    
    assert hasattr(canvas, "artifacts_widget")
    assert canvas.artifacts_widget in canvas.widgets
    assert canvas.artifacts_widget.isHidden()
    
    canvas.reset_layout()
    assert canvas.artifacts_widget.width() == 560
    
    # default layout of chat is unchanged
    assert canvas.chat_widget.x() == 30 + 520 + 20

def test_artifacts_widget_canvas_open_dismisses(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    canvas = DashboardCanvas(artifacts=store, demo=True)
    
    canvas.show()
    assert canvas.isVisible()
    
    calls = []
    monkeypatch.setattr("src.middleman.artifacts.open_version", lambda s, a, v: calls.append(True) or {"status": "ok"})
    
    canvas.artifacts_widget.open_requested.emit("1", 1)
    settle(QApplication.instance(), 0.05)
    
    assert not canvas.isVisible()
    assert len(calls) == 1

def test_document_preview_cap(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    widget = ArtifactsWidget(store=store, runner=fake_runner)
    
    class FakeRec:
        def __init__(self, t, i, d, k, v=1):
            self.title = t
            self.artifact_id = i
            self.created_at = d
            self.kind = k
            self.version = v
            self.path = str(tmp_path / f"{i}.md")
            
    widget._versions = [FakeRec("T1", "1", "d", "document", 1)]
    widget._current_version_index = 0
    
    # Below 50,000 chars
    short_content = "Short document content.\nLine 2."
    widget._on_doc_read("1", 1, short_content)
    assert "Showing the first 50,000 characters" not in widget.math_view.markdown_source
    assert widget.math_view.markdown_source == short_content
    
    # Above 50,000 chars, with line break
    long_content = "a" * 49990 + "\n" + "b" * 20
    widget._on_doc_read("1", 1, long_content)
    assert "Showing the first 50,000 characters" in widget.math_view.markdown_source
    assert widget.math_view.markdown_source.startswith("a" * 49990)
    assert "b" not in widget.math_view.markdown_source
    
    # Above 50,000 chars, no line break
    super_long = "x" * 60000
    widget._on_doc_read("1", 1, super_long)
    assert "Showing the first 50,000 characters" in widget.math_view.markdown_source
    assert widget.math_view.markdown_source.startswith("x" * 50000)
    assert len(widget.math_view.markdown_source) < 50200  # 50000 + notice length


# --- Real worker threads (the default runner): results must come back through signals ---

def wait_until(cond, timeout=2.0):
    """Run a real QEventLoop until cond() holds or the timeout passes."""
    from PyQt6.QtCore import QEventLoop
    loop = QEventLoop()
    poll = QTimer()
    poll.setInterval(10)
    poll.timeout.connect(lambda: loop.quit() if cond() else None)
    poll.start()
    QTimer.singleShot(int(timeout * 1000), loop.quit)
    if not cond():
        loop.exec()
    poll.stop()
    return cond()


class _Rec:
    def __init__(self, title, aid, kind="document", version=1, path=""):
        self.title = title
        self.artifact_id = aid
        self.created_at = "2026-10-09T10:00:00Z"
        self.kind = kind
        self.version = version
        self.path = path


class _ThreadStore:
    def __init__(self, items=None, versions=None, list_error=None):
        self.items = items or []
        self._versions = versions or {}
        self.list_error = list_error
        self.folder = None

    def list(self, limit=500):
        if self.list_error:
            raise RuntimeError(self.list_error)
        return self.items

    def versions(self, aid):
        return self._versions.get(aid, [])


def _select_first_artifact(widget):
    for i in range(widget.list_widget.count()):
        it = widget.list_widget.item(i)
        if it.flags() & Qt.ItemFlag.ItemIsSelectable:
            widget.list_widget.setCurrentItem(it)
            return


def test_real_threads_list_fills():
    store = _ThreadStore(items=[_Rec("T1", "1"), _Rec("T2", "2")])
    widget = ArtifactsWidget(store=store)  # default runner: a real thread
    widget.refresh()
    assert wait_until(lambda: widget.list_widget.count() > 0)
    assert widget.list_widget.count() == 3  # a day header and two rows


def test_real_threads_selecting_loads_versions(tmp_path):
    p = tmp_path / "1.md"
    p.write_text("body", encoding="utf-8")
    recs = [_Rec("T1", "1", version=1, path=str(p)), _Rec("T1", "1", version=2, path=str(p))]
    store = _ThreadStore(items=[recs[1]], versions={"1": recs})
    widget = ArtifactsWidget(store=store)
    widget.refresh()
    assert wait_until(lambda: widget.list_widget.count() > 0)
    _select_first_artifact(widget)
    assert wait_until(lambda: len(widget._versions) == 2)
    assert widget.version_lbl.text() == "v2 of 2"


def test_real_threads_document_text_reaches_preview(tmp_path):
    p = tmp_path / "1.md"
    p.write_text("Hello from the thread", encoding="utf-8")
    rec = _Rec("T1", "1", path=str(p))
    store = _ThreadStore(items=[rec], versions={"1": [rec]})
    widget = ArtifactsWidget(store=store)
    widget.refresh()
    assert wait_until(lambda: widget.list_widget.count() > 0)
    _select_first_artifact(widget)
    assert wait_until(lambda: widget.preview_stack.currentIndex() == 3)
    assert widget.math_view.markdown_source == "Hello from the thread"


def test_real_threads_missing_document_shows_error(tmp_path):
    rec = _Rec("T1", "1", path=str(tmp_path / "gone.md"))
    store = _ThreadStore(items=[rec], versions={"1": [rec]})
    widget = ArtifactsWidget(store=store)
    widget.refresh()
    assert wait_until(lambda: widget.list_widget.count() > 0)
    _select_first_artifact(widget)
    assert wait_until(lambda: widget.empty_lbl.text().startswith("File missing"))


def test_real_threads_figure_goes_through_thumbnail_loader(tmp_path):
    img = QImage(40, 20, QImage.Format.Format_RGB32)
    img.fill(0xFF3366)
    p = tmp_path / "fig.png"
    assert img.save(str(p))
    rec = _Rec("Fig", "1", kind="figure", path=str(p))
    store = _ThreadStore(items=[rec], versions={"1": [rec]})
    widget = ArtifactsWidget(store=store)
    widget.refresh()
    assert wait_until(lambda: widget.list_widget.count() > 0)
    _select_first_artifact(widget)
    assert wait_until(lambda: widget.preview_stack.currentIndex() == 2)
    assert not widget.figure_lbl.pixmap().isNull()


def test_real_threads_failing_list_shows_error_in_status_line():
    store = _ThreadStore(list_error="disk on fire")
    widget = ArtifactsWidget(store=store)
    widget.refresh()
    assert wait_until(lambda: "disk on fire" in widget.status_line.text())
    assert widget.status_line.text() == "Couldn't load the artifacts: disk on fire"


def test_real_threads_save_as_shows_saved_in_status_line(tmp_path, monkeypatch):
    import src.artifacts_widget as aw
    rec = _Rec("T1", "1", path=str(tmp_path / "1.md"))
    store = _ThreadStore(items=[rec], versions={"1": [rec]})
    widget = ArtifactsWidget(store=store)
    widget._versions = [rec]
    widget._current_version_index = 0
    target = str(tmp_path / "save.md")
    monkeypatch.setattr(aw.QFileDialog, "getSaveFileName", lambda *args: (target, ""))
    monkeypatch.setattr("src.middleman.artifacts.save_version", lambda s, a, v, p: {"ok": True, "title": "T1"})
    widget._on_save_clicked()
    assert wait_until(lambda: widget.status_line.text().startswith("Saved"))
    assert widget.status_line.text() == f"Saved T1 v1 to {target}"


def test_real_threads_canvas_open_failure_shows_in_widget_status_line(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    canvas = DashboardCanvas(artifacts=store, demo=True)
    monkeypatch.setattr(
        "src.middleman.artifacts.open_version",
        lambda s, a, v: {"status": "failed", "title": "My Doc", "reason": "no viewer"},
    )
    canvas.artifacts_widget.open_requested.emit("1", 1)
    assert wait_until(lambda: "Couldn't open" in canvas.artifacts_widget.status_line.text())
    assert canvas.artifacts_widget.status_line.text() == "Couldn't open My Doc: no viewer"


def test_canvas_open_uses_the_store_a_callable_returns(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    calls = []
    canvas = DashboardCanvas(artifacts=lambda: store, demo=True)

    def fake_open(s, a, v):
        calls.append(s)
        return {"status": "quicklook", "title": "T"}

    monkeypatch.setattr("src.middleman.artifacts.open_version", fake_open)
    canvas.artifacts_widget.open_requested.emit("1", 1)
    assert wait_until(lambda: len(calls) == 1)
    assert calls[0] is store


def test_real_threads_destroying_widget_mid_read_raises_no_thread_exception(tmp_path, monkeypatch):
    import builtins
    import threading
    from PyQt6 import sip

    p = tmp_path / "slow.md"
    p.write_text("hello", encoding="utf-8")
    rec = _Rec("Slow", "1", path=str(p))
    store = _ThreadStore(items=[rec], versions={"1": [rec]})
    widget = ArtifactsWidget(store=store)

    started = threading.Event()
    release = threading.Event()
    done = threading.Event()
    real_open = builtins.open
    target = os.path.normcase(str(p))

    # Reason: block the real worker thread deterministically mid-read so the widget is deleted before emit.
    def blocking_open(file, *args, **kwargs):
        if os.path.normcase(str(file)) == target:
            started.set()
            release.wait(timeout=5.0)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", blocking_open)

    thread_errors = []
    orig_hook = threading.excepthook
    threading.excepthook = lambda args: thread_errors.append(args.exc_value)

    orig_run_task = widget._run_task
    def tracked_run(fn):
        def wrapped():
            try:
                fn()
            finally:
                done.set()
        orig_run_task(wrapped)
    widget._run_task = tracked_run

    try:
        widget._show_document(rec)
        assert started.wait(timeout=5.0)
        sip.delete(widget)
        release.set()
        assert done.wait(timeout=5.0)
    finally:
        threading.excepthook = orig_hook

    assert thread_errors == []


def test_real_threads_save_exception_reports_failure_status(tmp_path, monkeypatch):
    import threading
    import src.artifacts_widget as aw

    rec = _Rec("T1", "1", path=str(tmp_path / "1.md"))
    store = _ThreadStore(items=[rec], versions={"1": [rec]})
    widget = ArtifactsWidget(store=store)
    widget._versions = [rec]
    widget._current_version_index = 0
    target = str(tmp_path / "save.md")
    # Reason: avoid opening a native OS file-save dialog during headless widget testing.
    monkeypatch.setattr(aw.QFileDialog, "getSaveFileName", lambda *args: (target, ""))

    def exploding_save(s, a, v, p):
        raise RuntimeError("disk full")

    # Reason: inject an unexpected save failure to test _do_save's catch-all exception handler.
    monkeypatch.setattr("src.middleman.artifacts.save_version", exploding_save)

    thread_errors = []
    orig_hook = threading.excepthook
    threading.excepthook = lambda args: thread_errors.append(args.exc_value)
    try:
        widget._on_save_clicked()
        assert wait_until(lambda: "disk full" in widget.status_line.text())
        assert widget.status_line.text().startswith("Couldn't save")
    finally:
        threading.excepthook = orig_hook

    assert thread_errors == []


@pytest.mark.medium
def test_real_threads_destroying_widget_mid_thumbnail_load_survives_and_raises_no_exception():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = r'''
import sys, threading
from PyQt6 import sip
from PyQt6.QtWidgets import QApplication
import src.artifacts_widget as aw
from src.hud import ThumbnailLoader

app = QApplication([])
errors = []
threading.excepthook = lambda args: errors.append(args.exc_value)

started = threading.Event()
release = threading.Event()

class SlowThumbLoader(ThumbnailLoader):
    def run(self):
        started.set()
        release.wait(2.0)
        self.failed.emit(self.path)

aw.ThumbnailLoader = SlowThumbLoader

class FigRec:
    artifact_id = "f1"
    version = 1
    kind = "figure"
    path = "fake.png"

w = aw.ArtifactsWidget(store=None)
w._show_figure(FigRec())
loader = w._image_loader
assert started.wait(5.0)
sip.delete(w)
release.set()
assert loader.wait(5000)
app.processEvents()
assert errors == [], f"Thread errors: {errors}"
print("THUMBNAIL_SURVIVED")
'''
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Process aborted/failed rc={proc.returncode} stderr={proc.stderr!r}"
    assert "THUMBNAIL_SURVIVED" in proc.stdout


def test_artifacts_widget_cancels_image_loaders_on_about_to_quit(monkeypatch):
    import threading
    import src.artifacts_widget as aw
    from src.hud import ThumbnailLoader

    started = threading.Event()
    release = threading.Event()

    class SlowThumbLoader(ThumbnailLoader):
        def run(self):
            started.set()
            release.wait(2.0)

    # Reason: keep a ThumbnailLoader in flight without disk I/O to verify QApplication.aboutToQuit cancels it.
    monkeypatch.setattr(aw, "ThumbnailLoader", SlowThumbLoader)

    class FigRec:
        artifact_id = "f1"
        version = 1
        kind = "figure"
        path = "fake.png"

    app = QApplication.instance()
    w = aw.ArtifactsWidget(store=None)
    w._show_figure(FigRec())
    loader = w._image_loader
    assert started.wait(5.0)
    assert loader._canceled is False

    app.aboutToQuit.emit()
    assert loader._canceled is True

    release.set()
    assert loader.wait(5000)
    app.processEvents()
    w.deleteLater()
    app.processEvents()
