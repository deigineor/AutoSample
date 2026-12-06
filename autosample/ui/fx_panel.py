"""Effect chain UI: the chain list on the Processing tab, the plugin catalog/picker, plugin editor windows."""
from __future__ import annotations

import os
import sys
import threading

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..fxchain import HOST, pedalboard_available
from ..i18n import tr
from ..plugins import Catalog, PluginInfo, Scanner, make_key, scan_single
from . import style as S

_vst3_editor_busy = False     # pedalboard's show_editor() runs a nested event loop: one at a time


# ======================================================================
# plugin editor windows
# ======================================================================
class Vst2EditorWindow(QWidget):
    """Hosts a VST2 editor: the plugin draws into a native child window we give it."""
    closed = Signal(str)

    def __init__(self, sid: str, title: str, inst, parent=None):
        super().__init__(parent, Qt.Window | Qt.WindowCloseButtonHint | Qt.WindowMinimizeButtonHint)
        self.sid = sid
        self.inst = inst
        self.setWindowTitle(title)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.view = QWidget(self)
        self.view.setAttribute(Qt.WA_NativeWindow)
        self.view.setAttribute(Qt.WA_PaintOnScreen)      # Qt must not paint over the plugin's drawing
        self.view.setUpdatesEnabled(False)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.view)
        inst.p.on_resize = self._plugin_resize
        w, h = inst.p.open_editor(int(self.view.winId()))
        self._plugin_resize(w, h)
        self.timer = QTimer(self)
        self.timer.timeout.connect(inst.p.idle_editor)
        self.timer.start(30)
        inst.editor_open = True

    def _plugin_resize(self, w, h):
        self.view.setFixedSize(QSize(w, h))
        self.setFixedSize(QSize(w, h))

    def paintEngine(self):
        return None

    def closeEvent(self, e):
        self.timer.stop()
        try:
            self.inst.p.on_resize = None
            if self.inst.p is not None:
                self.inst.p.close_editor()
        except Exception:  # noqa: BLE001
            pass
        self.inst.editor_open = False
        self.closed.emit(self.sid)
        super().closeEvent(e)


def dark_title_bar(hwnd: int):
    """Dark window frame like the main window (Windows 10 2004+ / 11; silently ignored elsewhere)."""
    if sys.platform != "win32":
        return
    import ctypes
    val = ctypes.c_int(1)
    for attr in (20, 19):       # DWMWA_USE_IMMERSIVE_DARK_MODE (newer, then pre-20H1 value)
        try:
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), attr,
                                                          ctypes.byref(val), ctypes.sizeof(val)) == 0:
                return
        except Exception:  # noqa: BLE001
            return


class _Vst3WindowAdopter:
    """pedalboard opens its editor as a window titled "Pedalboard" at the screen corner (title bar
    off-screen). While show_editor() spins its loop Qt timers still fire, so find that window, name it
    after the plugin, centre it over our main window and make it owned by it (stays on top of it)."""

    def __init__(self, title: str, main: QWidget):
        self.title = title
        self.main = main
        self.tries = 0
        self._icons = []                # keep HICONs alive while the window exists
        self.timer = QTimer()
        self.timer.timeout.connect(self._tick)
        if sys.platform == "win32":
            self.timer.start(50)

    def stop(self):
        self.timer.stop()

    def _tick(self):
        import ctypes
        from ctypes import wintypes
        self.tries += 1
        if self.tries > 600:        # slow plugins can take a while to open their window
            self.timer.stop()
            return
        u = ctypes.windll.user32
        pid = os.getpid()
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(h, _):
            p = wintypes.DWORD()
            u.GetWindowThreadProcessId(h, ctypes.byref(p))
            if p.value == pid and u.IsWindowVisible(h):
                buf = ctypes.create_unicode_buffer(64)
                u.GetWindowTextW(h, buf, 64)
                if buf.value == "Pedalboard":
                    found.append(h)
            return True

        u.EnumWindows(cb, 0)
        if not found:
            return
        self.timer.stop()
        h = found[0]
        main = int(self.main.winId())
        r, m = wintypes.RECT(), wintypes.RECT()
        u.GetWindowRect(h, ctypes.byref(r))
        u.GetWindowRect(main, ctypes.byref(m))
        w, ht = r.right - r.left, r.bottom - r.top
        x = m.left + (m.right - m.left - w) // 2
        y = max(m.top + 40, m.top + (m.bottom - m.top - ht) // 2)
        # keep the title bar on screen (work area of the monitor the main window is on)
        mon = u.MonitorFromWindow(main, 2)

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]
        mi = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
        if u.GetMonitorInfoW(mon, ctypes.byref(mi)):
            wa = mi.rcWork
            x = max(wa.left, min(x, wa.right - w))
            y = max(wa.top, min(y, wa.bottom - ht))
        u.SetWindowTextW(h, f"{self.title} — AutoSample")
        u.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        u.SetWindowLongPtrW(h, -8, main)                  # GWLP_HWNDPARENT: owned by the main window
        u.SetWindowPos(h, 0, x, y, 0, 0, 0x0001 | 0x0004)  # SWP_NOSIZE | SWP_NOZORDER
        self._set_icon(u, h)
        dark_title_bar(h)
        u.SetForegroundWindow(h)

    def _set_icon(self, u, h):
        """Our icon instead of python.exe's / the blank one in the plugin window's title bar and taskbar."""
        icon = self.main.windowIcon()
        if icon.isNull():
            return
        import ctypes
        from ctypes import wintypes
        u.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_size_t]
        for kind, size in ((0, 16), (1, 32)):                 # ICON_SMALL, ICON_BIG
            try:
                hicon = icon.pixmap(size, size).toImage().toHICON()
            except Exception:  # noqa: BLE001
                return
            self._icons.append(hicon)
            u.SendMessageW(h, 0x0080, kind, int(hicon))      # WM_SETICON


# ======================================================================
# plugin picker / catalog
# ======================================================================
class PluginPicker(QDialog):
    def __init__(self, parent=None, instruments: bool = False):
        super().__init__(parent)
        self.instruments = instruments
        self.setWindowTitle(tr("Choose a VST instrument") if instruments else tr("Add an effect plugin"))
        self.resize(820, 640)
        self.catalog = Catalog.load()
        self.chosen: PluginInfo | None = None
        self.scanner: Scanner | None = None

        v = QVBoxLayout(self)
        top = QHBoxLayout()
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText(tr("Search by name or vendor…"))
        self.ed_search.textChanged.connect(self._fill)
        self.cb_filter = QComboBox()
        if instruments:
            self.cb_filter.addItem(tr("All instruments"), "all")
        else:
            self.cb_filter.addItem(tr("Noise reduction"), "noise")
            self.cb_filter.addItem(tr("All effects"), "all")
        self.cb_filter.addItem("VST3", "VST3")
        self.cb_filter.addItem("VST2", "VST2")
        if instruments:
            self.cb_filter.addItem(tr("All plugins (if yours is missing)"), "any")
        self.cb_filter.currentIndexChanged.connect(self._fill)
        top.addWidget(self.ed_search, 1)
        top.addWidget(self.cb_filter)
        v.addLayout(top)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([tr("Plugin"), tr("Vendor"), tr("Format")])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(0, Qt.AscendingOrder)
        hh = self.tree.header()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.tree.itemDoubleClicked.connect(lambda *_: self._accept())
        v.addWidget(self.tree, 1)

        self.lbl = QLabel("", objectName="Muted")
        self.lbl.setWordWrap(True)
        v.addWidget(self.lbl)
        self.bar = QProgressBar()
        self.bar.setFixedHeight(6)
        self.bar.hide()
        v.addWidget(self.bar)

        row = QHBoxLayout()
        self.b_scan = QPushButton(tr("⟳  Scan plugins"))
        self.b_scan.setToolTip(tr("Look for new and changed plugins in the standard VST folders "
                                  "and your own folders"))
        self.b_scan.clicked.connect(lambda: self._scan(False))
        b_more = QPushButton("…")
        b_more.setFixedWidth(34)
        m = QMenu(self)
        m.addAction(tr("Full rescan"), lambda: self._scan(True))
        m.addAction(tr("Retry failed plugins"), lambda: self._scan(False, retry=True))
        m.addAction(tr("Add a plugin folder…"), self._add_dir)
        m.addAction(tr("Show scanned folders"), self._show_dirs)
        m.addAction(tr("Show plugins that failed"), self._show_failed)
        b_more.setMenu(m)
        self.b_browse = QPushButton(tr("Browse for a file…"))
        self.b_browse.setToolTip(tr("Add a .vst3 / .dll plugin directly, without scanning"))
        self.b_browse.clicked.connect(self._browse)
        self.b_add = QPushButton(tr("Choose") if instruments else tr("Add to chain"), objectName="Primary")
        self.b_add.clicked.connect(self._accept)
        b_cancel = QPushButton(tr("Cancel"))
        b_cancel.clicked.connect(self.reject)
        row.addWidget(self.b_scan)
        row.addWidget(b_more)
        row.addWidget(self.b_browse)
        row.addStretch(1)
        row.addWidget(b_cancel)
        row.addWidget(self.b_add)
        v.addLayout(row)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)
        if not self.catalog.files:
            self.cb_filter.setCurrentIndex(0 if instruments else 1)
            QTimer.singleShot(0, lambda: self._scan(False))      # first use: scan right away
        self._fill()

    # ------------------------------------------------------------------
    def _fill(self):
        q = self.ed_search.text().strip().lower()
        flt = self.cb_filter.currentData()
        self.tree.clear()
        n = 0
        if self.instruments:
            pool = self.catalog.all() if flt == "any" else self.catalog.instruments()
        else:
            pool = self.catalog.effects()
        for p in pool:
            if flt == "noise" and not p.is_noise:
                continue
            if flt in ("VST2", "VST3") and p.format != flt:
                continue
            if q and q not in f"{p.name} {p.vendor} {os.path.basename(p.path)}".lower():
                continue
            if p.format == "VST3" and not pedalboard_available():
                continue
            it = QTreeWidgetItem([p.name, p.vendor, p.format])
            it.setData(0, Qt.UserRole, p.key)
            it.setToolTip(0, p.path)
            self.tree.addTopLevelItem(it)
            n += 1
        total = len(pool)
        failed = len(self.catalog.failed())
        if not self.catalog.files:
            self.lbl.setText(tr("No plugins scanned yet."))
        else:
            txt = (tr("Shown: {n} of {total} plugins.", n=n, total=total) if self.instruments
                   else tr("Shown: {n} of {total} effects.", n=n, total=total))
            if failed:
                txt += " " + tr("{n} file(s) could not be loaded (menu “…” → show).", n=failed)
            if flt == "noise":
                txt += " " + tr("The noise filter guesses by name — switch to “All effects” if yours is missing.")
            self.lbl.setText(txt)
        if self.tree.topLevelItemCount():
            self.tree.setCurrentItem(self.tree.topLevelItem(0))

    def _accept(self):
        it = self.tree.currentItem()
        if it is None:
            return
        self.chosen = self.catalog.plugins.get(it.data(0, Qt.UserRole))
        if self.chosen:
            self.accept()

    # ------------------------------------------------------------------
    def _scan(self, full: bool, retry: bool = False):
        if self.scanner is not None:
            return
        self.scanner = Scanner(self.catalog, full=full, retry_failed=retry)
        self.scanner.start()
        self.b_scan.setEnabled(False)
        self.bar.show()
        self.bar.setRange(0, 0)
        self.timer.start(200)

    def _poll(self):
        sc = self.scanner
        if sc is None:
            return
        done, total, cur, fin = sc.state()
        if total:
            self.bar.setRange(0, total)
            self.bar.setValue(done)
        names = ", ".join(os.path.basename(c) for c in cur[:3])
        self.lbl.setText(tr("Scanning… {done} / {total}  {names}", done=done, total=total, names=names)
                         if total else tr("Looking for plugin files…"))
        if fin:
            self.timer.stop()
            self.scanner = None
            self.bar.hide()
            self.b_scan.setEnabled(True)
            self._fill()

    def _add_dir(self):
        d = QFileDialog.getExistingDirectory(self, tr("Plugin folder"))
        if d and d not in self.catalog.extra_dirs:
            self.catalog.extra_dirs.append(d)
            self.catalog.save()
            self._scan(False)

    def _show_dirs(self):
        dirs = self.catalog.dirs()
        QMessageBox.information(self, tr("Scanned folders"), "\n".join(dirs) or "—")

    def _show_failed(self):
        f = self.catalog.failed()
        text = "\n\n".join(f"{p}\n   {e}" for p, e in sorted(f.items())) or "—"
        box = QMessageBox(QMessageBox.Information, tr("Plugins that failed"),
                          tr("These files are skipped. They may be 32-bit, need authorization, or crash when "
                             "loaded outside their usual host."), parent=self)
        box.setDetailedText(text)
        box.exec()

    def _browse(self):
        lib = "*.dll" if sys.platform == "win32" else "*.so"
        flt = f"VST (*.vst3 {lib});;VST3 (*.vst3);;VST2 ({lib})"
        path, _ = QFileDialog.getOpenFileName(self, tr("Choose a plugin"), "", flt)
        if not path:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            found = scan_single(path)
        except Exception as e:  # noqa: BLE001
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, tr("Plugin"), tr("Could not load the plugin:\n{e}", e=e))
            return
        QApplication.restoreOverrideCursor()
        found = [p for p in found if p.is_instrument_like == self.instruments] or found
        for p in found:
            self.catalog.plugins[p.key] = p
        self.catalog.files[path] = {"mtime": os.path.getmtime(path)}
        self.catalog.save()
        self.chosen = found[0]
        self.accept()

    def done(self, r):
        if self.scanner is not None:
            self.scanner.cancel()
        super().done(r)


# ======================================================================
# the chain list (Processing tab)
# ======================================================================
class FxChainPanel(QWidget):
    changed = Signal()
    previewRequested = Signal()
    message = Signal(str, str)        # level, text

    def __init__(self, parent=None):
        super().__init__(parent)
        self.editors: dict[str, Vst2EditorWindow] = {}
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)

        self.ch_on = QCheckBox(tr("Apply the effect chain to every take"))
        self.ch_on.toggled.connect(self._toggle_on)
        v.addWidget(self.ch_on)

        self.list = QListWidget()
        self.list.setDragDropMode(QAbstractItemView.InternalMove)
        self.list.setDefaultDropAction(Qt.MoveAction)
        self.list.setWordWrap(True)
        self.list.setMinimumHeight(110)
        self.list.setMaximumHeight(190)
        self.list.setStyleSheet(f"QListWidget {{ background: {S.PANEL2}; border: 1px solid {S.BORDER}; "
                                f"border-radius: 5px; }} QListWidget::item {{ padding: 5px; }} "
                                f"QListWidget::item:selected {{ background: {S.ACCENT_DIM}; }}")
        self.list.model().rowsMoved.connect(self._rows_moved)
        self.list.itemChanged.connect(self._item_changed)
        self.list.itemDoubleClicked.connect(lambda *_: self.open_editor())
        self.list.currentRowChanged.connect(lambda *_: self._update_buttons())
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu)
        v.addWidget(self.list)

        row = QHBoxLayout()
        row.setSpacing(4)
        self.b_add = QPushButton(tr("+ Add"))
        self.b_add.setToolTip(tr("Add a VST plugin to the end of the chain"))
        self.b_del = QPushButton("−")
        self.b_del.setToolTip(tr("Remove the selected plugin"))
        self.b_up = QPushButton("▲")
        self.b_up.setToolTip(tr("Move up (earlier in the chain)"))
        self.b_down = QPushButton("▼")
        self.b_down.setToolTip(tr("Move down (later in the chain)"))
        self.b_ui = QPushButton(tr("Interface…"))
        self.b_ui.setToolTip(tr("Open the plugin's own window (double-click works too)"))
        for b in (self.b_del, self.b_up, self.b_down):
            b.setFixedWidth(34)
        self.b_add.clicked.connect(self.add_plugin)
        self.b_del.clicked.connect(self.remove_selected)
        self.b_up.clicked.connect(lambda: self._move(-1))
        self.b_down.clicked.connect(lambda: self._move(1))
        self.b_ui.clicked.connect(self.open_editor)
        row.addWidget(self.b_add)
        row.addWidget(self.b_del)
        row.addWidget(self.b_up)
        row.addWidget(self.b_down)
        row.addStretch(1)
        row.addWidget(self.b_ui)
        v.addLayout(row)

        row2 = QHBoxLayout()
        self.ch_live = QCheckBox(tr("Hear the chain in the monitor"))
        self.ch_live.setToolTip(tr("Run the live input through the plugins while monitoring — to tune them by ear "
                                   "or let a noise reducer learn the noise profile"))
        self.ch_live.toggled.connect(self._toggle_live)
        self.b_prev = QPushButton(tr("▶  Selected sample through chain"))
        self.b_prev.setToolTip(tr("Play the sample selected in the table processed by the current chain"))
        self.b_prev.clicked.connect(self.previewRequested.emit)
        row2.addWidget(self.ch_live)
        row2.addStretch(1)
        row2.addWidget(self.b_prev)
        v.addLayout(row2)

        hint = QLabel(tr("Plugins process the whole take (with the pre-roll, which adaptive noise reducers use "
                         "to learn the noise) before trimming, in order from top to bottom. Plugin settings are "
                         "saved with the session and presets."), objectName="Muted")
        hint.setWordWrap(True)
        v.addWidget(hint)
        if not pedalboard_available():
            w = QLabel(tr("VST3 support is unavailable in this build — only VST2 plugins can be used."),
                       objectName="Muted")
            w.setStyleSheet(f"color: {S.WARN};")
            w.setWordWrap(True)
            v.addWidget(w)
        self.refresh()

    # ------------------------------------------------------------------
    def refresh(self):
        self.list.blockSignals(True)
        cur = self._current_id()
        self.list.clear()
        for s in HOST.slots:
            it = QListWidgetItem(f"{s.name}    {s.format}")
            it.setData(Qt.UserRole, s.id)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsDragEnabled)
            it.setCheckState(Qt.Checked if s.enabled else Qt.Unchecked)
            err = HOST.errors.get(s.id)
            if err:
                it.setForeground(Qt.red)
                it.setText(f"{s.name}    ⚠ {tr('not loaded')}")
                it.setToolTip(f"{s.path}\n{err}")
            else:
                it.setToolTip(s.path)
            self.list.addItem(it)
            if s.id == cur:
                self.list.setCurrentItem(it)
        if not HOST.slots:
            it = QListWidgetItem(tr("Empty — press “+ Add” to insert a noise reducer or any other VST effect"))
            it.setFlags(Qt.NoItemFlags)
            it.setForeground(Qt.gray)
            self.list.addItem(it)
        self.list.blockSignals(False)
        self.ch_on.blockSignals(True)
        self.ch_on.setChecked(HOST.enabled)
        self.ch_on.blockSignals(False)
        self.ch_live.blockSignals(True)
        self.ch_live.setChecked(HOST.live)
        self.ch_live.blockSignals(False)
        self._update_buttons()

    def _current_id(self):
        it = self.list.currentItem()
        return it.data(Qt.UserRole) if it is not None else None

    def _update_buttons(self):
        sid = self._current_id()
        has = sid is not None
        busy = getattr(self, "_running", False)
        self.b_add.setEnabled(not busy)
        self.b_del.setEnabled(has and not busy)
        self.b_up.setEnabled(has and not busy)
        self.b_down.setEnabled(has and not busy)
        self.b_ui.setEnabled(has and sid in HOST.instances)
        self.list.setDragEnabled(not busy)

    def set_running(self, on: bool):
        self._running = on
        self.b_prev.setEnabled(not on)
        self._update_buttons()

    # ------------------------------------------------------------------
    def add_plugin(self):
        dlg = PluginPicker(self.window())
        if dlg.exec() != QDialog.Accepted or dlg.chosen is None:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            s = HOST.add(dlg.chosen)
        finally:
            QApplication.restoreOverrideCursor()
        if s.id in HOST.errors:
            self.message.emit("err", tr("Could not load {name}: {e}", name=s.name, e=HOST.errors[s.id]))
        else:
            self.message.emit("ok", tr("Effect added: {name}", name=s.name))
        self.refresh()
        self.list.setCurrentRow(len(HOST.slots) - 1)
        self.changed.emit()

    def remove_selected(self):
        sid = self._current_id()
        if sid is None:
            return
        ed = self.editors.pop(sid, None)
        if ed is not None:
            ed.close()
        inst = HOST.instances.get(sid)
        if inst is not None and inst.editor_open:
            return     # a VST3 editor is still open on it
        HOST.remove(sid)
        self.refresh()
        self.changed.emit()

    def _move(self, d):
        sid = self._current_id()
        if sid is None:
            return
        HOST.move(sid, d)
        self.refresh()
        self.changed.emit()

    def _rows_moved(self, *_):
        ids = [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())]
        HOST.reorder([i for i in ids if i])
        self.changed.emit()

    def _item_changed(self, it):
        s = HOST.slot(it.data(Qt.UserRole))
        if s is not None:
            s.enabled = it.checkState() == Qt.Checked
            self.changed.emit()

    def _toggle_on(self, on):
        HOST.enabled = on
        self.changed.emit()

    def _toggle_live(self, on):
        HOST.live = on

    def _menu(self, pos):
        sid = self._current_id()
        m = QMenu(self)
        if sid:
            m.addAction(tr("Interface…"), self.open_editor)
            if sid in HOST.errors:
                m.addAction(tr("Try loading again"), self._reload)
            m.addSeparator()
            m.addAction(tr("Remove"), self.remove_selected)
        m.addAction(tr("+ Add"), self.add_plugin)
        m.exec(self.list.viewport().mapToGlobal(pos))

    def _reload(self):
        sid = self._current_id()
        if sid and HOST.reload(sid):
            self.message.emit("ok", tr("Loaded: {name}", name=HOST.slot(sid).name))
        self.refresh()

    # ------------------------------------------------------------------
    def open_editor(self):
        global _vst3_editor_busy
        sid = self._current_id()
        s = HOST.slot(sid) if sid else None
        inst = HOST.instances.get(sid) if sid else None
        if s is None or inst is None:
            return
        if s.format == "VST2":
            ed = self.editors.get(sid)
            if ed is not None:
                ed.raise_()
                ed.activateWindow()
                return
            if not inst.has_editor:
                self.message.emit("warn", tr("{name} has no interface of its own.", name=s.name))
                return
            try:
                ed = Vst2EditorWindow(sid, s.name, inst, self.window())
            except Exception as e:  # noqa: BLE001
                self.message.emit("err", tr("Could not open the interface: {e}", e=e))
                return
            ed.closed.connect(self._editor_closed)
            HOST.listening.add(sid)
            self._listen_hint()
            self.editors[sid] = ed
            ed.show()
            dark_title_bar(int(ed.winId()))
            main = self.window().frameGeometry()
            ed.move(main.center() - ed.rect().center())
            return
        # VST3 through pedalboard: show_editor() blocks in its own event loop until the window is closed
        if _vst3_editor_busy:
            self.message.emit("warn", tr("Close the open VST3 plugin window first."))
            return
        _vst3_editor_busy = True
        HOST.listening.add(sid)
        self._listen_hint()
        inst.editor_open = True
        self.b_ui.setEnabled(False)
        adopt = _Vst3WindowAdopter(s.name, self.window())
        try:
            inst.p.show_editor(threading.Event())
        except Exception as e:  # noqa: BLE001
            self.message.emit("err", tr("Could not open the interface: {e}", e=e))
        finally:
            adopt.stop()
            HOST.listening.discard(sid)
            inst.editor_open = False
            _vst3_editor_busy = False
            self._update_buttons()
        HOST.sync_states()
        self.changed.emit()

    def _listen_hint(self):
        if not getattr(self, "_hinted", False):
            self._hinted = True
            self.message.emit("info", tr("While a plugin window is open, the plugin receives the live audio input "
                                         "(meters, noise learning). To learn the noise, keep the synth silent. "
                                         "To hear the result, turn on “Monitor” and “Hear the chain in the monitor”."))

    def _editor_closed(self, sid):
        HOST.listening.discard(sid)
        self.editors.pop(sid, None)
        HOST.sync_states()
        self.changed.emit()

    def close_editors(self):
        for ed in list(self.editors.values()):
            ed.close()
        self.editors.clear()


__all__ = ["FxChainPanel", "PluginPicker", "make_key"]
