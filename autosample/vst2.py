"""Minimal VST2 host over ctypes (Windows .dll / Linux .so).

pedalboard (JUCE) only hosts VST3 on Windows, but many noise reducers still ship as VST2 only,
so the classic VST 2.4 ABI is implemented here directly: load the library, call its entry point
with our audioMaster callback, process with processReplacing, save/restore state via chunks or
parameters, and embed the plugin editor into a native window handle we hand it."""
from __future__ import annotations

import ctypes
import os
import sys
import threading
from ctypes import (
    CFUNCTYPE,
    POINTER,
    Structure,
    c_char,
    c_char_p,
    c_double,
    c_float,
    c_int16,
    c_int32,
    c_ssize_t,
    c_void_p,
    cast,
    create_string_buffer,
    string_at,
)

import numpy as np

intptr = c_ssize_t
MAGIC = int.from_bytes(b"VstP", "big")

# effect opcodes
effOpen, effClose, effSetProgram, effGetProgram = 0, 1, 2, 3
effGetParamName = 8
effSetSampleRate, effSetBlockSize, effMainsChanged = 10, 11, 12
effEditGetRect, effEditOpen, effEditClose, effEditIdle = 13, 14, 15, 19
effGetChunk, effSetChunk = 23, 24
effProcessEvents = 25
effGetPlugCategory = 35
effGetEffectName, effGetVendorString, effGetProductString = 45, 47, 48
effCanDo = 51
effGetVstVersion = 58
effStartProcess, effStopProcess = 71, 72
effSetProcessPrecision = 77

effFlagsHasEditor = 1 << 0
effFlagsCanReplacing = 1 << 4
effFlagsProgramChunks = 1 << 5
effFlagsIsSynth = 1 << 8

kPlugCategSynth = 2
kPlugCategShell = 10

# audioMaster opcodes
amAutomate, amVersion, amCurrentId, amIdle = 0, 1, 2, 3
amGetTime = 7
amIOChanged = 13
amSizeWindow = 15
amGetSampleRate, amGetBlockSize = 16, 17
amGetCurrentProcessLevel = 23
kVstProcessLevelOffline = 4
kVstMidiType = 1
kVstTempoValid = 1 << 10
amGetAutomationState = 24
amGetVendorString, amGetProductString, amGetVendorVersion = 32, 33, 34
amCanDo = 37
amGetLanguage = 38
amUpdateDisplay, amBeginEdit, amEndEdit = 42, 43, 44

Dispatcher = CFUNCTYPE(intptr, c_void_p, c_int32, c_int32, intptr, c_void_p, c_float)
ProcessFn = CFUNCTYPE(None, c_void_p, POINTER(POINTER(c_float)), POINTER(POINTER(c_float)), c_int32)
SetParam = CFUNCTYPE(None, c_void_p, c_int32, c_float)
GetParam = CFUNCTYPE(c_float, c_void_p, c_int32)
AudioMaster = CFUNCTYPE(intptr, c_void_p, c_int32, c_int32, intptr, c_void_p, c_float)


class AEffect(Structure):
    _fields_ = [
        ("magic", c_int32),
        ("dispatcher", c_void_p),
        ("process", c_void_p),
        ("setParameter", c_void_p),
        ("getParameter", c_void_p),
        ("numPrograms", c_int32),
        ("numParams", c_int32),
        ("numInputs", c_int32),
        ("numOutputs", c_int32),
        ("flags", c_int32),
        ("resvd1", intptr),
        ("resvd2", intptr),
        ("initialDelay", c_int32),
        ("realQualities", c_int32),
        ("offQualities", c_int32),
        ("ioRatio", c_float),
        ("object", c_void_p),
        ("user", c_void_p),
        ("uniqueID", c_int32),
        ("version", c_int32),
        ("processReplacing", c_void_p),
        ("processDoubleReplacing", c_void_p),
        ("future", c_char * 56),
    ]


class ERect(Structure):
    _fields_ = [("top", c_int16), ("left", c_int16), ("bottom", c_int16), ("right", c_int16)]


class VstMidiEvent(Structure):
    _fields_ = [
        ("type", c_int32), ("byteSize", c_int32), ("deltaFrames", c_int32), ("flags", c_int32),
        ("noteLength", c_int32), ("noteOffset", c_int32), ("midiData", c_char * 4),
        ("detune", c_char), ("noteOffVelocity", c_char), ("reserved1", c_char), ("reserved2", c_char),
    ]


def _vst_events(midi: list[tuple[int, bytes]], realtime: bool):
    """A VstEvents block for effProcessEvents. The returned objects must stay alive until process() returns."""
    n = len(midi)

    class VstEvents(Structure):
        _fields_ = [("numEvents", c_int32), ("reserved", intptr), ("events", c_void_p * max(2, n))]

    evs = (VstMidiEvent * n)()
    block = VstEvents(numEvents=n)
    for i, (delta, data) in enumerate(midi):
        e = evs[i]
        e.type = kVstMidiType
        e.byteSize = ctypes.sizeof(VstMidiEvent)
        e.deltaFrames = int(delta)
        e.flags = 1 if realtime else 0          # kVstMidiEventIsRealtime
        e.midiData = bytes(data[:3]).ljust(4, b"\0")
        block.events[i] = ctypes.addressof(e)
    return block, evs


class VstTimeInfo(Structure):
    _fields_ = [
        ("samplePos", c_double), ("sampleRate", c_double), ("nanoSeconds", c_double),
        ("ppqPos", c_double), ("tempo", c_double), ("barStartPos", c_double),
        ("cycleStartPos", c_double), ("cycleEndPos", c_double),
        ("timeSigNumerator", c_int32), ("timeSigDenominator", c_int32),
        ("smpteOffset", c_int32), ("smpteFrameRate", c_int32), ("samplesToNextClock", c_int32),
        ("flags", c_int32),
    ]


_HOST_CAN_DO = {b"sendVstEvents", b"sendVstMidiEvent", b"sendVstTimeInfo", b"sizeWindow",
                b"supplyIdle", b"supportShell", b"openFileSelector", b"startStopProcess"}

_instances: dict[int, "Vst2Plugin"] = {}      # AEffect address -> plugin (for the shared callback)
_loading = threading.local()                  # sample rate while the entry point runs (no AEffect yet)


@AudioMaster
def _audio_master(effect, opcode, index, value, ptr, opt):
    plug = _instances.get(effect or 0)
    try:
        if opcode == amVersion:
            return 2400
        if opcode == amGetSampleRate:
            return int(plug.sr if plug else getattr(_loading, "sr", 48000))
        if opcode == amGetBlockSize:
            return plug.block if plug else 512
        if opcode == amGetTime:
            if plug is None:
                return 0
            plug._time.sampleRate = plug.sr
            return ctypes.addressof(plug._time)
        if opcode == amCanDo and ptr:
            return 1 if string_at(ptr) in _HOST_CAN_DO else 0
        if opcode in (amGetVendorString, amGetProductString) and ptr:
            ctypes.memmove(ptr, b"AutoSample\0", 11)
            return 1
        if opcode == amGetVendorVersion:
            return 1000
        if opcode == amGetLanguage:
            return 1
        if opcode == amGetCurrentProcessLevel:
            return kVstProcessLevelOffline if plug is not None and plug.offline else 0
        if opcode == amGetAutomationState:
            return 1
        if opcode == amSizeWindow:
            if plug and plug.on_resize:
                plug.on_resize(int(index), int(value))
            return 1
        if opcode in (amUpdateDisplay, amIOChanged, amIdle, amBeginEdit, amEndEdit, amAutomate):
            return 1
    except Exception:  # noqa: BLE001 - never let a Python exception cross into the plugin
        return 0
    return 0


def _load_library(path: str):
    if sys.platform == "win32":
        # plugins often load sibling DLLs from their own folder
        try:
            os.add_dll_directory(os.path.dirname(os.path.abspath(path)))
        except (OSError, AttributeError):
            pass
        return ctypes.WinDLL(path)
    return ctypes.CDLL(path)


class Vst2Plugin:
    """One loaded VST2 effect instance."""

    def __init__(self, path: str, sr: float = 48000, block: int = 512):
        self.path = path
        self.sr = float(sr)
        self.block = int(block)
        self.on_resize = None
        self.offline = False          # report offline processing (sample players then load synchronously)
        self._time = VstTimeInfo(sampleRate=self.sr, tempo=120.0, timeSigNumerator=4, timeSigDenominator=4,
                                 flags=kVstTempoValid)
        self._editor_open = False
        self._lib = _load_library(path)
        entry = None
        for name in ("VSTPluginMain", "main", "main_plugin"):
            try:
                entry = getattr(self._lib, name)
                break
            except AttributeError:
                continue
        if entry is None:
            raise RuntimeError("not a VST2 plugin (no VSTPluginMain entry point)")
        entry.restype = c_void_p
        entry.argtypes = [AudioMaster]
        _loading.sr = self.sr
        addr = entry(_audio_master)
        if not addr:
            raise RuntimeError("the plugin refused to load")
        self._addr = addr
        self.eff = AEffect.from_address(addr)
        if self.eff.magic != MAGIC:
            raise RuntimeError("bad VST2 magic")
        _instances[addr] = self
        self._dispatcher = Dispatcher(self.eff.dispatcher)
        self._set_param = SetParam(self.eff.setParameter)
        self._get_param = GetParam(self.eff.getParameter)
        if not (self.eff.flags & effFlagsCanReplacing) or not self.eff.processReplacing:
            raise RuntimeError("the plugin does not support processReplacing")
        self._process = ProcessFn(self.eff.processReplacing)

        self.dispatch(effOpen)
        self.category = self.dispatch(effGetPlugCategory)
        self.name = self._string(effGetEffectName) or self._string(effGetProductString) \
            or os.path.splitext(os.path.basename(path))[0]
        self.vendor = self._string(effGetVendorString)
        self.dispatch(effSetProcessPrecision, 0, 0)    # 32-bit float
        self._configure(self.sr, self.block)
        self._running = False

    # ------------------------------------------------------------------
    def dispatch(self, opcode, index=0, value=0, ptr=None, opt=0.0) -> int:
        return int(self._dispatcher(self._addr, opcode, index, value, ptr, opt))

    def _string(self, opcode) -> str:
        buf = create_string_buffer(256)
        self.dispatch(opcode, 0, 0, buf)
        return buf.value.decode("latin-1", "replace").strip()

    def _configure(self, sr, block):
        self.sr, self.block = float(sr), int(block)
        self.dispatch(effSetSampleRate, 0, 0, None, self.sr)
        self.dispatch(effSetBlockSize, 0, self.block)

    def _resume(self):
        if not self._running:
            self.dispatch(effMainsChanged, 0, 1)
            self.dispatch(effStartProcess)
            self._running = True

    def _suspend(self):
        if self._running:
            self.dispatch(effStopProcess)
            self.dispatch(effMainsChanged, 0, 0)
            self._running = False

    @property
    def is_synth(self) -> bool:
        return bool(self.eff.flags & effFlagsIsSynth) or self.category == kPlugCategSynth

    @property
    def is_shell(self) -> bool:
        return self.category == kPlugCategShell

    @property
    def has_editor(self) -> bool:
        return bool(self.eff.flags & effFlagsHasEditor)

    @property
    def latency(self) -> int:
        return max(0, int(self.eff.initialDelay))

    # ------------------------------------------------------------------
    def reset(self):
        """Clear the plugin's internal buffers (tails, adaptive state) between takes."""
        was = self._running
        self._suspend()
        if was:
            self._resume()

    def process(self, x: np.ndarray, sr: float, reset: bool = True) -> np.ndarray:
        """x: (frames, channels) float32. Returns the same shape, latency-compensated."""
        n, nch = x.shape
        if float(sr) != self.sr:
            self._suspend()
            self._configure(sr, self.block)
        if reset:
            self._suspend()
        self._resume()
        lat = self.latency if reset else 0
        ni, no = max(1, self.eff.numInputs), max(1, self.eff.numOutputs)
        total = n + lat
        src = np.zeros((ni, total + self.block), np.float32)
        for c in range(ni):
            src[c, :n] = x[:, min(c, nch - 1)]      # mono input feeds every plugin input
        dst = np.zeros((no, total + self.block), np.float32)
        in_ptrs = (POINTER(c_float) * ni)()
        out_ptrs = (POINTER(c_float) * no)()
        fptr = POINTER(c_float)
        bs = self.block
        for pos in range(0, total, bs):
            k = min(bs, total - pos)
            for c in range(ni):
                in_ptrs[c] = cast(src[c, pos:].ctypes.data, fptr)
            for c in range(no):
                out_ptrs[c] = cast(dst[c, pos:].ctypes.data, fptr)
            self._process(self._addr, in_ptrs, out_ptrs, k)
        out = dst[:, lat:lat + n].T
        if no >= nch:
            y = out[:, :nch]
        else:
            y = np.repeat(out[:, :1], nch, axis=1)
        return np.ascontiguousarray(y, dtype=np.float32)

    def render(self, midi: list[tuple[int, bytes]], nframes: int, sr: float, reset: bool = False,
               realtime: bool = False) -> np.ndarray:
        """Instrument rendering: feed MIDI events [(frame, bytes)] and return (nframes, outputs) float32.
        State carries over between calls unless reset; events outside 0..nframes-1 are clamped."""
        if float(sr) != self.sr:
            self._suspend()
            self._configure(sr, self.block)
        if reset:
            self._suspend()
        self._resume()
        ni, no = max(1, self.eff.numInputs), max(1, self.eff.numOutputs)
        bs = self.block
        src = np.zeros((ni, bs), np.float32)
        dst = np.zeros((no, nframes + bs), np.float32)
        in_ptrs = (POINTER(c_float) * ni)()
        out_ptrs = (POINTER(c_float) * no)()
        fptr = POINTER(c_float)
        for c in range(ni):
            in_ptrs[c] = cast(src[c].ctypes.data, fptr)
        events = sorted(((min(max(0, int(f)), max(0, nframes - 1)), bytes(d)) for f, d in midi), key=lambda e: e[0])
        k_ev = 0
        for pos in range(0, nframes, bs):
            k = min(bs, nframes - pos)
            chunk = []
            while k_ev < len(events) and events[k_ev][0] < pos + k:
                chunk.append((events[k_ev][0] - pos, events[k_ev][1]))
                k_ev += 1
            keep = None
            if chunk:
                keep = _vst_events(chunk, realtime)
                self.dispatch(effProcessEvents, 0, 0, ctypes.byref(keep[0]))
            for c in range(no):
                out_ptrs[c] = cast(dst[c, pos:].ctypes.data, fptr)
            src.fill(0)
            self._process(self._addr, in_ptrs, out_ptrs, k)
            self._time.samplePos += k
            del keep
        return np.ascontiguousarray(dst[:, :nframes].T, dtype=np.float32)

    # ------------------------------------------------------------------
    def get_state(self) -> bytes:
        """Chunk if the plugin supports it, otherwise all parameter values (prefixed so we can tell them apart)."""
        if self.eff.flags & effFlagsProgramChunks:
            p = c_void_p()
            size = self.dispatch(effGetChunk, 0, 0, ctypes.byref(p))
            if size > 0 and p.value:
                return b"CHNK" + string_at(p.value, size)
        vals = np.array([self._get_param(self._addr, i) for i in range(self.eff.numParams)], np.float32)
        return b"PRMS" + vals.tobytes()

    def set_state(self, data: bytes):
        if not data:
            return
        tag, body = data[:4], data[4:]
        if tag == b"CHNK" and body:
            buf = create_string_buffer(body, len(body))
            self._keep_chunk = buf     # some plugins read the chunk lazily
            self.dispatch(effSetChunk, 0, len(body), buf)
        elif tag == b"PRMS":
            vals = np.frombuffer(body, np.float32)
            for i, v in enumerate(vals[: self.eff.numParams]):
                self._set_param(self._addr, i, float(v))

    # ------------------------------------------------------------------
    def editor_size(self) -> tuple[int, int]:
        p = POINTER(ERect)()
        self.dispatch(effEditGetRect, 0, 0, ctypes.byref(p))
        if p:
            r = p.contents
            return max(50, r.right - r.left), max(30, r.bottom - r.top)
        return 400, 300

    def open_editor(self, hwnd: int) -> tuple[int, int]:
        if self._editor_open:
            self.close_editor()
        self.editor_size()            # some plugins need GetRect before Open
        self.dispatch(effEditOpen, 0, 0, c_void_p(hwnd))
        self._editor_open = True
        return self.editor_size()

    def idle_editor(self):
        if self._editor_open:
            self.dispatch(effEditIdle)

    def close_editor(self):
        if self._editor_open:
            self._editor_open = False
            self.dispatch(effEditClose)

    def close(self):
        if not getattr(self, "_addr", None):
            return
        try:
            self.close_editor()
            self._suspend()
            self.dispatch(effClose)
        finally:
            _instances.pop(self._addr, None)
            self._addr = None


def is_vst2_file(path: str) -> bool:
    ext = os.path.splitext(path)[1].lower()
    return ext == (".dll" if sys.platform == "win32" else ".so")


__all__ = ["Vst2Plugin", "is_vst2_file", "c_char_p"]
