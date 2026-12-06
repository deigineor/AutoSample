"""The "Instrument" tab: choose what is sampled — a hardware synth or a VST instrument hosted here."""
from __future__ import annotations

import os
import threading

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from ..i18n import tr
from ..instrument import HOST as INST
from . import fx_panel
from . import style as S
from .fx_panel import PluginPicker, Vst2EditorWindow, _Vst3WindowAdopter, dark_title_bar


class InstrumentPanel(QWidget):
    changed = Signal()
    sourceChanged = Signal(str)          # "hardware" | "vsti"
    message = Signal(str, str)           # level, text

    def __init__(self, sample_rate=lambda: 48000, parent=None):
        super().__init__(parent)
        self.sample_rate = sample_rate
        self.editor: Vst2EditorWindow | None = None
        self._running = False
        v = QVBoxLayout(self)
        v.setContentsMargins(14, 4, 14, 14)
        v.setSpacing(10)

        # ---- source ----
        g1 = QGroupBox(tr("What to sample"))
        l1 = QVBoxLayout(g1)
        l1.setContentsMargins(0, 8, 0, 0)
        self.rb_hw = QRadioButton(tr("Hardware synth"))
        self.rb_vsti = QRadioButton(tr("VST instrument"))
        self.grp = QButtonGroup(self)
        self.grp.addButton(self.rb_hw)
        self.grp.addButton(self.rb_vsti)
        self.rb_hw.setChecked(True)
        self.rb_hw.toggled.connect(self._source_toggled)
        for rb, text in ((self.rb_hw, tr("MIDI out → synth → audio input, recorded in real time")),
                         (self.rb_vsti, tr("A VST3 / VST2 synth or sampler played and recorded inside AutoSample"))):
            l1.addWidget(rb)
            sub = QLabel(text, objectName="Muted")
            sub.setWordWrap(True)
            sub.setContentsMargins(24, 0, 0, 4)
            l1.addWidget(sub)
        v.addWidget(g1)

        # ---- the plugin ----
        self.g2 = QGroupBox(tr("VST instrument"))
        l2 = QVBoxLayout(self.g2)
        l2.setContentsMargins(0, 8, 0, 0)
        l2.setSpacing(8)
        card = QWidget()
        card.setStyleSheet(f"background: {S.PANEL2}; border: 1px solid {S.BORDER}; border-radius: 5px;")
        lc = QVBoxLayout(card)
        lc.setContentsMargins(10, 8, 10, 8)
        self.lbl_name = QLabel("")
        self.lbl_name.setStyleSheet("font-size: 15px; font-weight: 600; border: none;")
        self.lbl_info = QLabel("", objectName="Muted")
        self.lbl_info.setStyleSheet("border: none;")
        self.lbl_info.setWordWrap(True)
        lc.addWidget(self.lbl_name)
        lc.addWidget(self.lbl_info)
        l2.addWidget(card)

        row = QHBoxLayout()
        row.setSpacing(4)
        self.b_pick = QPushButton(tr("Choose…"))
        self.b_pick.setToolTip(tr("Pick a VST3 / VST2 instrument from the scanned plugins"))
        self.b_ui = QPushButton(tr("Interface…"))
        self.b_ui.setToolTip(tr("Open the instrument's own window to choose a preset or tweak the sound"))
        self.b_reload = QPushButton(tr("Try loading again"))
        self.b_del = QPushButton(tr("Remove"))
        self.b_pick.clicked.connect(self.pick)
        self.b_ui.clicked.connect(self.open_editor)
        self.b_reload.clicked.connect(self._reload)
        self.b_del.clicked.connect(self._remove)
        row.addWidget(self.b_pick)
        row.addWidget(self.b_ui)
        row.addWidget(self.b_reload)
        row.addStretch(1)
        row.addWidget(self.b_del)
        l2.addLayout(row)

        self.ch_stereo = QCheckBox(tr("Record in stereo"))
        self.ch_stereo.setChecked(True)
        self.ch_stereo.setToolTip(tr("Off: the instrument's stereo output is mixed down to mono"))
        self.ch_rt = QCheckBox(tr("Render in real time"))
        self.ch_rt.setToolTip(tr("By default takes are rendered faster than real time. Turn this on for sample "
                                 "players that stream from disk (Kontakt and the like) if notes come out silent "
                                 "or incomplete."))
        self.ch_stereo.toggled.connect(self.changed.emit)
        self.ch_rt.toggled.connect(self.changed.emit)
        l2.addWidget(self.ch_stereo)
        l2.addWidget(self.ch_rt)

        hint = QLabel(tr("AutoSample sends the notes, velocities, aftertouch/CC layers, swells and program changes "
                         "from the “Recording” tab straight to the plugin on the MIDI channel from the “Connection” "
                         "tab, and records its output sample-accurately at the sample rate chosen there. No audio "
                         "input or MIDI port is needed. The keyboard above plays the instrument through the "
                         "playback output; the effect chain and all processing apply as usual. The instrument "
                         "and its settings are saved with the session and presets."), objectName="Muted")
        hint.setWordWrap(True)
        l2.addWidget(hint)
        v.addWidget(self.g2)
        v.addStretch(1)
        self.refresh()

    # ------------------------------------------------------------------
    @property
    def source(self) -> str:
        return "vsti" if self.rb_vsti.isChecked() else "hardware"

    def set_source(self, src: str):
        (self.rb_vsti if src == "vsti" else self.rb_hw).setChecked(True)
        self.refresh()

    def _source_toggled(self, *_):
        self.refresh()
        self.sourceChanged.emit(self.source)
        self.changed.emit()

    def set_running(self, on: bool):
        self._running = on
        self.refresh()

    def refresh(self):
        vsti = self.rb_vsti.isChecked()
        self.g2.setEnabled(vsti)
        slot, inst = INST.slot, INST.inst
        if slot is None:
            self.lbl_name.setText(tr("No instrument chosen"))
            self.lbl_info.setText(tr("Press “Choose…” to pick a synth or sampler plugin."))
            self.lbl_name.setStyleSheet("font-size: 15px; font-weight: 600; border: none;")
        else:
            self.lbl_name.setText(slot.name)
            if INST.error:
                self.lbl_name.setStyleSheet(f"font-size: 15px; font-weight: 600; border: none; color: {S.REC};")
                self.lbl_info.setText(tr("Not loaded: {e}", e=INST.error))
            else:
                self.lbl_name.setStyleSheet("font-size: 15px; font-weight: 600; border: none;")
                self.lbl_info.setText(f"{slot.format}  ·  {os.path.basename(slot.path)}")
            self.lbl_info.setToolTip(slot.path)
        busy = self._running
        self.b_pick.setEnabled(not busy)
        self.b_del.setEnabled(slot is not None and not busy)
        self.b_ui.setEnabled(inst is not None)
        self.b_reload.setVisible(slot is not None and bool(INST.error))
        self.ch_stereo.setEnabled(not busy)
        self.ch_rt.setEnabled(not busy)
        for rb in (self.rb_hw, self.rb_vsti):
            rb.setEnabled(not busy)

    # ------------------------------------------------------------------
    def pick(self):
        dlg = PluginPicker(self.window(), instruments=True)
        if dlg.exec() != QDialog.Accepted or dlg.chosen is None:
            return
        self.close_editor()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            err = INST.set_plugin(dlg.chosen, float(self.sample_rate()))
        finally:
            QApplication.restoreOverrideCursor()
        if err:
            self.message.emit("err", tr("Could not load {name}: {e}", name=dlg.chosen.name, e=err))
        else:
            self.message.emit("ok", tr("Instrument: {name}", name=dlg.chosen.name))
        self.refresh()
        self.changed.emit()

    def _reload(self):
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            err = INST.reload(float(self.sample_rate()))
        finally:
            QApplication.restoreOverrideCursor()
        if not err:
            self.message.emit("ok", tr("Loaded: {name}", name=INST.name))
        self.refresh()

    def _remove(self):
        if INST.inst is not None and INST.inst.editor_open and self.editor is None:
            return     # a VST3 editor is still open on it
        self.close_editor()
        INST.clear()
        self.refresh()
        self.changed.emit()

    # ------------------------------------------------------------------
    def open_editor(self):
        slot, inst = INST.slot, INST.inst
        if slot is None or inst is None:
            return
        if slot.format == "VST2":
            if self.editor is not None:
                self.editor.raise_()
                self.editor.activateWindow()
                return
            if not inst.has_editor:
                self.message.emit("warn", tr("{name} has no interface of its own.", name=slot.name))
                return
            try:
                ed = Vst2EditorWindow("instrument", slot.name, inst, self.window())
            except Exception as e:  # noqa: BLE001
                self.message.emit("err", tr("Could not open the interface: {e}", e=e))
                return
            ed.closed.connect(self._editor_closed)
            self.editor = ed
            ed.show()
            dark_title_bar(int(ed.winId()))
            ed.move(self.window().frameGeometry().center() - ed.rect().center())
            return
        # VST3: pedalboard's show_editor() blocks in its own loop; live playing keeps working meanwhile
        if fx_panel._vst3_editor_busy:
            self.message.emit("warn", tr("Close the open VST3 plugin window first."))
            return
        fx_panel._vst3_editor_busy = True
        inst.editor_open = True
        self.b_ui.setEnabled(False)
        adopt = _Vst3WindowAdopter(slot.name, self.window())
        try:
            inst.p.show_editor(threading.Event())
        except Exception as e:  # noqa: BLE001
            self.message.emit("err", tr("Could not open the interface: {e}", e=e))
        finally:
            adopt.stop()
            inst.editor_open = False
            fx_panel._vst3_editor_busy = False
            self.refresh()
        INST.sync_state()
        self.changed.emit()

    def _editor_closed(self, _sid):
        self.editor = None
        INST.sync_state()
        self.changed.emit()

    def close_editor(self):
        if self.editor is not None:
            self.editor.close()
            self.editor = None
