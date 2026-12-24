import os
import threading
from datetime import datetime, timezone
from typing import Optional, Callable, Any

from PyQt6 import sip
from PyQt6.QtCore import Qt, pyqtSignal, QSize, QThread
from PyQt6.QtGui import QColor, QFont, QImage, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QListWidget, QListWidgetItem, QStackedWidget, QScrollArea, QSizePolicy, QFrame,
    QFileDialog
)

from src.base_widget import BaseDashboardWidget
from src.transcript import log_once
from src.hud import ThumbnailLoader
from src.chat_widget import MathTextView
from src.middleman.artifacts import ArtifactStore, build_slug


class ElidingLabel(QLabel):
    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setTextFormat(Qt.TextFormat.PlainText)

    def paintEvent(self, event):
        painter = QPainter(self)
        metrics = self.fontMetrics()
        elided = metrics.elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width())
        painter.drawText(self.rect(), self.alignment(), elided)

    def minimumSizeHint(self):
        return QSize(10, self.fontMetrics().height())


class ArtifactsWidget(BaseDashboardWidget):
    open_requested = pyqtSignal(str, int)

    # Worker results come back to the Qt thread through these signals (queued connections):
    # a QTimer.singleShot called from a worker thread never fires, as that thread has no event loop.
    _refresh_finished = pyqtSignal(object, object)  # (items, error text or None)
    _versions_loaded_sig = pyqtSignal(str, object)  # (artifact_id, versions)
    _versions_failed_sig = pyqtSignal(str, object)  # (artifact_id, error text)
    _doc_read_sig = pyqtSignal(str, int, object)  # (artifact_id, version, text)
    _doc_failed_sig = pyqtSignal(str, int, object)  # (artifact_id, version, error text)
    _save_finished = pyqtSignal(object, str, int, str)  # (result, title, version, path)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        store: Any = None,
        runner: Any = None,
    ):
        super().__init__(parent, widget_id="artifacts", display_name="Artifacts")
        self.set_title("Artifacts", "✦")
        
        self._store_source = store  # a store, a callable returning one, or None; read via _get_store()
        self.runner = runner

        self._refresh_finished.connect(self._on_refresh_done)
        self._versions_loaded_sig.connect(self._on_versions_loaded)
        self._versions_failed_sig.connect(self._on_versions_error)
        self._doc_read_sig.connect(self._on_doc_read)
        self._doc_failed_sig.connect(self._on_doc_failed)
        self._save_finished.connect(self._on_save_done)

        self._loaded_items = []
        self._versions = []
        self._current_selection = None  # artifact_id
        self._current_version_index = 0  # 0-indexed in self._versions (oldest first)
        
        self._refresh_in_flight = False
        self._refresh_queued = False
        self._load_versions_in_flight_for = None
        self._image_loader = None
        active_loaders: set[ThumbnailLoader] = set()
        self._active_image_loaders = active_loaders

        def _cleanup_image_loaders(_obj=None):
            for loader in list(active_loaders):
                loader.cancel()
                for sig in (loader.loaded, loader.failed):
                    try:
                        sig.disconnect()
                    except TypeError:
                        # Expected during teardown when the signal has no connected slots.
                        pass

        self.destroyed.connect(_cleanup_image_loaders)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(_cleanup_image_loaders)

            def _disconnect_quit(_obj=None):
                try:
                    app.aboutToQuit.disconnect(_cleanup_image_loaders)
                except TypeError:
                    # Expected during teardown when already disconnected from aboutToQuit.
                    pass

            self.destroyed.connect(_disconnect_quit)

        self._init_header_controls()
        self._init_ui()

        if self._get_store() is None:
            self._show_empty_state("No artifacts yet. Ask the middle-man for a document or a figure.")

    def _get_store(self) -> Optional[ArtifactStore]:
        if callable(self._store_source):
            return self._store_source()
        return self._store_source

    def _emit_if_alive(self, sig_name: str, *args) -> None:
        if sip.isdeleted(self):
            return
        try:
            getattr(self, sig_name).emit(*args)
        except RuntimeError:
            if not sip.isdeleted(self):
                raise

    def _run_task(self, func: Callable):
        if self.runner is not None:
            if callable(self.runner):
                self.runner(func)
            elif hasattr(self.runner, "submit"):
                self.runner.submit(func)
            elif isinstance(self.runner, threading.Thread):
                threading.Thread(target=func, daemon=True).start()
            else:
                threading.Thread(target=func, daemon=True).start()
        else:
            threading.Thread(target=func, daemon=True).start()

    def _init_header_controls(self):
        self.refresh_btn = QPushButton("↻", self.header)
        self.refresh_btn.setFixedSize(22, 22)
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.setToolTip("Refresh list")
        self.refresh_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: rgba(233, 233, 237, 0.7); "
            "font-size: 11pt; border-radius: 4px; } "
            "QPushButton:hover { background: rgba(233, 233, 237, 0.12); color: #ffffff; }"
        )
        self.refresh_btn.clicked.connect(self.refresh)
        
        self.stepper_container = QWidget(self.header)
        stepper_layout = QHBoxLayout(self.stepper_container)
        stepper_layout.setContentsMargins(0, 0, 0, 0)
        stepper_layout.setSpacing(4)
        
        self.prev_btn = QPushButton("‹", self.stepper_container)
        self.prev_btn.setFixedSize(22, 22)
        self.prev_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.prev_btn.setStyleSheet(self.refresh_btn.styleSheet())
        self.prev_btn.clicked.connect(self._on_prev_version)
        
        self.version_lbl = QLabel("v1 of 1", self.stepper_container)
        self.version_lbl.setStyleSheet("color: #e9e9ed; font-size: 9pt;")
        
        self.next_btn = QPushButton("›", self.stepper_container)
        self.next_btn.setFixedSize(22, 22)
        self.next_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.next_btn.setStyleSheet(self.refresh_btn.styleSheet())
        self.next_btn.clicked.connect(self._on_next_version)
        
        stepper_layout.addWidget(self.prev_btn)
        stepper_layout.addWidget(self.version_lbl)
        stepper_layout.addWidget(self.next_btn)
        
        # Insert before collapse button
        self.header.action_layout.insertWidget(0, self.refresh_btn)
        self.header.action_layout.insertWidget(1, self.stepper_container)
        self.stepper_container.hide()

    def _init_ui(self):
        main_layout = QHBoxLayout()
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(10)
        
        # Left list
        left_container = QWidget()
        left_layout = QVBoxLayout(left_container)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(4)
        
        self.list_widget = QListWidget()
        self.list_widget.setFixedWidth(200)
        self.list_widget.setStyleSheet(
            "QListWidget { background: transparent; border: none; outline: none; } "
            "QListWidget::item:selected { background: rgba(145, 132, 217, 0.2); border-radius: 4px; }"
        )
        self.list_widget.currentItemChanged.connect(self._on_item_selected)
        
        self.list_note_lbl = QLabel()
        self.list_note_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.5); font-size: 8pt; padding: 2px;")
        self.list_note_lbl.hide()
        
        left_layout.addWidget(self.list_widget)
        left_layout.addWidget(self.list_note_lbl)
        
        # Right preview
        right_container = QWidget()
        right_layout = QVBoxLayout(right_container)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)
        
        self.preview_stack = QStackedWidget()
        
        # Page 0: empty
        self.empty_lbl = QLabel("No artifacts yet.")
        self.empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.5); font-size: 10pt;")
        self.empty_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_stack.addWidget(self.empty_lbl)
        
        # Page 1: loading
        self.loading_lbl = QLabel("Loading…")
        self.loading_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.loading_lbl.setStyleSheet("color: #e9e9ed; font-size: 10pt;")
        self.preview_stack.addWidget(self.loading_lbl)
        
        # Page 2: figure
        self.figure_lbl = QLabel()
        self.figure_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.figure_lbl.setStyleSheet("background: transparent;")
        self.preview_stack.addWidget(self.figure_lbl)
        
        # Page 3: document
        self.doc_scroll = QScrollArea()
        self.doc_scroll.setWidgetResizable(True)
        self.doc_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.doc_scroll.setStyleSheet("background: transparent;")
        self.doc_container = QWidget()
        self.doc_container.setStyleSheet("background: transparent;")
        doc_layout = QVBoxLayout(self.doc_container)
        doc_layout.setContentsMargins(10, 10, 10, 10)
        
        self.math_view = MathTextView()
        doc_layout.addWidget(self.math_view)
        doc_layout.addStretch()
        self.doc_scroll.setWidget(self.doc_container)
        self.preview_stack.addWidget(self.doc_scroll)
        
        # Preview toolbar
        self.preview_toolbar = QWidget()
        toolbar_layout = QHBoxLayout(self.preview_toolbar)
        toolbar_layout.setContentsMargins(0, 8, 0, 0)
        toolbar_layout.addStretch()
        self.open_btn = QPushButton("Open")
        self.save_btn = QPushButton("Save as")
        for btn in (self.open_btn, self.save_btn):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                "QPushButton { background: rgba(233, 233, 237, 0.08); color: #e9e9ed; "
                "border: 1px solid rgba(233, 233, 237, 0.16); border-radius: 4px; padding: 4px 12px; font-size: 9pt; } "
                "QPushButton:hover { background: rgba(233, 233, 237, 0.14); }"
            )
            toolbar_layout.addWidget(btn)
        
        self.open_btn.clicked.connect(self._on_open_clicked)
        self.save_btn.clicked.connect(self._on_save_clicked)
        self.preview_toolbar.hide()
        
        right_layout.addWidget(self.preview_stack, 1)
        right_layout.addWidget(self.preview_toolbar)
        
        main_layout.addWidget(left_container)
        
        # Divider
        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.VLine)
        divider.setStyleSheet("color: rgba(233, 233, 237, 0.1);")
        main_layout.addWidget(divider)
        
        main_layout.addWidget(right_container, 1)
        self.content_layout.addLayout(main_layout, 1)
        
        # Status line
        self.status_line = QLabel()
        self.status_line.setStyleSheet("color: rgba(233, 233, 237, 0.5); font-size: 8.5pt;")
        self.status_line.setTextFormat(Qt.TextFormat.PlainText)
        self.content_layout.addWidget(self.status_line)
        self.status_line.hide()

    def _show_empty_state(self, msg: str):
        self.list_widget.clear()
        self.empty_lbl.setText(msg)
        self.preview_stack.setCurrentIndex(0)
        self.stepper_container.hide()
        self.preview_toolbar.hide()

    def _set_status(self, msg: str):
        if not msg:
            self.status_line.hide()
        else:
            self.status_line.setText(msg)
            self.status_line.show()

    def refresh(self):
        store = self._get_store()
        if store is None:
            return
        if self._refresh_in_flight:
            self._refresh_queued = True
            return
        self._refresh_in_flight = True
        
        def _do_load():
            try:
                items = store.list(limit=500)
                self._emit_if_alive("_refresh_finished", items, None)
            except Exception as e:
                err_str = str(e)
                self._emit_if_alive("_refresh_finished", [], err_str)

        self._run_task(_do_load)

    def _on_refresh_done(self, items, error):
        self._refresh_in_flight = False
        if error:
            self._set_status(f"Couldn't load the artifacts: {error}")
            self._show_empty_state("Failed to load.")
        else:
            self._populate_list(items)
            
        if self._refresh_queued:
            self._refresh_queued = False
            self.refresh()

    def _now(self):
        return datetime.now(timezone.utc).astimezone()

    def _format_day(self, iso_str: str) -> str:
        try:
            dt = datetime.fromisoformat(iso_str)
            now = self._now()
            dt_local = dt.astimezone()
            diff = now.date() - dt_local.date()
            if diff.days == 0:
                return "Today"
            elif diff.days == 1:
                return "Yesterday"
            else:
                return dt_local.strftime("%a %d %b")
        except (TypeError, ValueError, OSError, OverflowError) as e:
            log_once(f"artifacts_widget: _format_day failed ({type(e).__name__})")
            return "Unknown"

    def _format_time(self, iso_str: str) -> str:
        try:
            dt = datetime.fromisoformat(iso_str).astimezone()
            return dt.strftime("%H:%M")
        except (TypeError, ValueError, OSError, OverflowError) as e:
            log_once(f"artifacts_widget: _format_time failed ({type(e).__name__})")
            return ""

    def _populate_list(self, items):
        if not items:
            self._show_empty_state("No artifacts yet. Ask the middle-man for a document or a figure.")
            return

        old_sel_id = self._current_selection
        self.list_widget.clear()
        
        groups = {}
        for item in items:
            day = self._format_day(item.created_at)
            groups.setdefault(day, []).append(item)
            
        sel_item = None
        for day, group in groups.items():
            # Add header
            h_item = QListWidgetItem(self.list_widget)
            h_item.setFlags(Qt.ItemFlag.NoItemFlags)
            h_widget = QLabel(day)
            h_widget.setStyleSheet("color: rgba(233, 233, 237, 0.8); font-weight: bold; font-size: 9pt; padding-top: 6px;")
            h_item.setSizeHint(h_widget.sizeHint())
            self.list_widget.setItemWidget(h_item, h_widget)
            
            for item in group:
                l_item = QListWidgetItem(self.list_widget)
                l_item.setData(Qt.ItemDataRole.UserRole, item.artifact_id)
                
                w = QWidget()
                lay = QVBoxLayout(w)
                lay.setContentsMargins(4, 4, 4, 4)
                lay.setSpacing(2)
                
                title_lbl = ElidingLabel(item.title)
                title_lbl.setStyleSheet("color: #e9e9ed; font-size: 9.5pt;")
                title_lbl.setToolTip(item.title)
                
                kind_str = "Figure" if item.kind == "figure" else "Document"
                time_str = self._format_time(item.created_at)
                sub_lbl = QLabel(f"{kind_str} · v{item.version} · {time_str}")
                sub_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.5); font-size: 8pt;")
                
                lay.addWidget(title_lbl)
                lay.addWidget(sub_lbl)
                l_item.setSizeHint(QSize(180, 42))
                self.list_widget.setItemWidget(l_item, w)
                
                if item.artifact_id == old_sel_id:
                    sel_item = l_item

        if len(items) >= 500:
            self.list_note_lbl.setText("Showing the newest 500")
            self.list_note_lbl.show()
        else:
            self.list_note_lbl.hide()

        if sel_item:
            self.list_widget.setCurrentItem(sel_item)
        else:
            # Select first real item
            for i in range(self.list_widget.count()):
                it = self.list_widget.item(i)
                if it.flags() & Qt.ItemFlag.ItemIsSelectable:
                    self.list_widget.setCurrentItem(it)
                    break

    def _on_item_selected(self, current, previous):
        if current is None:
            return
        art_id = current.data(Qt.ItemDataRole.UserRole)
        if not art_id:
            return
        
        self._current_selection = art_id
        store = self._get_store()
        if store is None:
            return

        self._load_versions_in_flight_for = art_id
        self.preview_stack.setCurrentIndex(1)  # loading
        self.preview_toolbar.hide()
        self.stepper_container.hide()
        
        def _do_load_versions():
            try:
                versions = store.versions(art_id)
                self._emit_if_alive("_versions_loaded_sig", art_id, versions)
            except Exception as e:
                err_str = str(e)
                self._emit_if_alive("_versions_failed_sig", art_id, err_str)
                
        self._run_task(_do_load_versions)

    def _on_versions_loaded(self, req_art_id, versions):
        if req_art_id != self._current_selection or req_art_id != self._load_versions_in_flight_for:
            return
        if not versions:
            self.preview_stack.setCurrentIndex(0)
            self.empty_lbl.setText("Artifact not found.")
            return
            
        old_version = None
        if hasattr(self, '_versions') and self._versions and self._current_version_index < len(self._versions):
            curr_v = self._versions[self._current_version_index]
            if curr_v.artifact_id == req_art_id:
                old_version = curr_v.version
            
        self._versions = versions
        
        found_idx = len(versions) - 1
        if old_version is not None:
            for i, v in enumerate(versions):
                if v.version == old_version:
                    found_idx = i
                    break
                    
        self._current_version_index = found_idx
        self._show_current_version()

    def _on_versions_error(self, req_art_id, error):
        if req_art_id != self._current_selection:
            return
        self.preview_stack.setCurrentIndex(0)
        self.empty_lbl.setText(f"Error loading versions: {error}")

    def _show_current_version(self):
        if not self._versions:
            return
            
        total = len(self._versions)
        idx = self._current_version_index
        ver_record = self._versions[idx]
        
        if total > 1:
            self.stepper_container.show()
            self.version_lbl.setText(f"v{ver_record.version} of {self._versions[-1].version}")
            self.prev_btn.setEnabled(idx > 0)
            self.next_btn.setEnabled(idx < total - 1)
        else:
            self.stepper_container.hide()
            
        self.preview_toolbar.show()
        
        if self._image_loader is not None:
            self._image_loader.cancel()
            for sig, slot in (
                (self._image_loader.loaded, self._on_image_loaded),
                (self._image_loader.failed, self._on_image_failed),
            ):
                try:
                    sig.disconnect(slot)
                except TypeError:
                    # Expected when the previous loader's signal is already disconnected.
                    pass
            self._image_loader = None
            
        if ver_record.kind == "figure":
            self._show_figure(ver_record)
        else:
            self._show_document(ver_record)

    def _show_figure(self, record):
        self.preview_stack.setCurrentIndex(1)  # loading

        active_loaders = self._active_image_loaders
        loader = ThumbnailLoader(record.path, parent=None)
        self._image_loader = loader
        active_loaders.add(loader)
        loader.loaded.connect(self._on_image_loaded)
        loader.failed.connect(self._on_image_failed)
        loader.finished.connect(lambda l=loader: active_loaders.discard(l))
        loader.start()

    def _on_image_loaded(self, path, img: QImage):
        if self._versions and self._versions[self._current_version_index].path != path:
            return
        
        pixmap = QPixmap.fromImage(img)
        # Scale to fit inside preview stack
        avail_size = self.preview_stack.size()
        scaled = pixmap.scaled(avail_size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self.figure_lbl.setPixmap(scaled)
        self.preview_stack.setCurrentIndex(2)

    def _on_image_failed(self, path):
        if self._versions and self._versions[self._current_version_index].path != path:
            return
        self.preview_stack.setCurrentIndex(0)
        self.empty_lbl.setText("Picture missing")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Re-scale figure on resize if it's the current page
        if self.preview_stack.currentIndex() == 2 and getattr(self, "_versions", None):
            # Optimization: could cache the original QImage
            self._show_current_version()

    def _show_document(self, record):
        self.preview_stack.setCurrentIndex(1)  # loading
        
        req_id = record.artifact_id
        req_v = record.version
        
        def _read_doc():
            try:
                with open(record.path, "r", encoding="utf-8") as f:
                    content = f.read()
                self._emit_if_alive("_doc_read_sig", req_id, req_v, content)
            except Exception as e:
                err_str = str(e)
                self._emit_if_alive("_doc_failed_sig", req_id, req_v, err_str)
                
        self._run_task(_read_doc)

    def _on_doc_read(self, req_id, req_v, content):
        if not self._versions:
            return
        curr = self._versions[self._current_version_index]
        if curr.artifact_id != req_id or curr.version != req_v:
            return
            
        if len(content) > 50000:
            cut_idx = content[:50000].rfind('\n')
            if cut_idx > 0:
                content = content[:cut_idx]
            else:
                content = content[:50000]
            content += "\n\n*Showing the first 50,000 characters; Open shows the whole document.*"

        self.math_view.set_markdown(content)
        self.preview_stack.setCurrentIndex(3)
        self.doc_scroll.verticalScrollBar().setValue(0)

    def _on_doc_failed(self, req_id, req_v, error):
        if not self._versions:
            return
        curr = self._versions[self._current_version_index]
        if curr.artifact_id != req_id or curr.version != req_v:
            return
        self.preview_stack.setCurrentIndex(0)
        self.empty_lbl.setText(f"File missing ({error})")

    def _on_prev_version(self):
        if self._current_version_index > 0:
            self._current_version_index -= 1
            self._show_current_version()

    def _on_next_version(self):
        if self._current_version_index < len(self._versions) - 1:
            self._current_version_index += 1
            self._show_current_version()

    def _on_open_clicked(self):
        if not self._versions:
            return
        curr = self._versions[self._current_version_index]
        self.open_requested.emit(curr.artifact_id, curr.version)

    def _on_save_clicked(self):
        if not self._versions:
            return
        curr = self._versions[self._current_version_index]
        
        slug = build_slug(curr.title)
        ext = ".png" if curr.kind == "figure" else ".md"
        default_name = f"{slug}{ext}"
        docs_dir = os.path.expanduser("~/Documents")
        
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Artifact As",
            os.path.join(docs_dir, default_name),
            "Images (*.png)" if curr.kind == "figure" else "Markdown (*.md)"
        )
        if not file_path:
            return
            
        store = self._get_store()
        if store is None:
            return
            
        from src.middleman.artifacts import save_version
        
        def _do_save():
            try:
                res = save_version(store, curr.artifact_id, curr.version, file_path)
            except Exception as e:  # Returned in the result dict for _on_save_done to display.
                res = {"ok": False, "reason": str(e)}
            self._emit_if_alive("_save_finished", res, curr.title, curr.version, file_path)
            
        self._run_task(_do_save)

    def _on_save_done(self, res, title, version, path):
        if res.get("ok"):
            self._set_status(f"Saved {title} v{version} to {path}")
        else:
            reason = res.get("reason", "failed")
            self._set_status(f"Couldn't save {title} v{version} to {path}: {reason}")
