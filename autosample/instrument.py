"""VST instrument as the sound source: AutoSample sends it MIDI itself and records what it renders.

One instrument slot (a VST3 via pedalboard or a VST2 via our own host) lives in a module-level host,
like the effect chain, so it survives the main window being rebuilt. It is used two ways:

* offline — the sampling engine renders every take sample-accurately, faster than real time
  (or paced to real time for disk-streaming sample players);
* live — the audio output callback pulls blocks from it, so the on-screen keyboard and test notes
  can be heard while the sound is being tuned (also while the plugin's own window is open).

Both share one plugin instance, guarded by a lock; the live path never waits for it."""
from __future__ import annotations

import base64
import json
import threading
from collections import deque
from dataclasses import asdict

import numpy as np

from .fxchain import Slot, pedalboard_available
from .plugins import PluginInfo

RENDER_BLOCK = 512


class InstrumentPlugin:
    """Uniform rendering over a pedalboard VST3 instrument and our VST2 host."""

    def __init__(self, slot: Slot, sr: float):
        self.format = slot.format
        self.lock = threading.Lock()
        self.editor_open = False
        path = slot.load_path or slot.path
        if slot.format == "VST2":
            from .vst2 import Vst2Plugin
            self.p = Vst2Plugin(path, sr, RENDER_BLOCK)
            if not self.p.is_synth:
                self.p.close()
                raise RuntimeError("this VST2 plugin is an effect, not an instrument")
        else:
            import pedalboard

            # pedalboard's native code imports this module only when MIDI is sent to an instrument, so PyInstaller
            # cannot see it: import it explicitly (frozen exe failed with "No module named 'pedalboard.midi_utils'")
            import pedalboard.midi_utils  # noqa: F401
            self.p = pedalboard.load_plugin(path, plugin_name=slot.sub) if slot.sub else pedalboard.load_plugin(path)
            if not getattr(self.p, "is_instrument", False):
                raise RuntimeError("this VST3 plugin is an effect, not an instrument")
        if slot.state:
            try:
                self.set_state(base64.b64decode(slot.state))
            except Exception:  # noqa: BLE001 - a stale/foreign state must not block loading
                pass

    @property
    def has_editor(self) -> bool:
        return self.p.has_editor if self.format == "VST2" else True

    def render(self, midi: list[tuple[int, bytes]], nframes: int, sr: float, reset: bool = False,
               realtime: bool = False) -> np.ndarray:
        """midi: [(frame, raw bytes)] relative to the block start. Returns (nframes, 2) float32."""
        if nframes <= 0:
            return np.zeros((0, 2), np.float32)
        if self.format == "VST2":
            y = self.p.render(midi, nframes, sr, reset=reset, realtime=realtime)
        else:
            # pedalboard resets a VST3 by reloading it, which JUCE allows only on the main (message) thread:
            # elsewhere it raises "must be reloaded on the main thread". The engine thread therefore skips it;
            # the caller resets on the main thread beforehand (reset()) and all-notes-off clears the rest.
            if reset and threading.current_thread() is not threading.main_thread():
                reset = False
            last = (nframes - 1) / sr
            msgs = [(bytes(d), min(max(0, f), nframes - 1) / sr if f < nframes else last) for f, d in midi]
            y = self.p(msgs, duration=nframes / sr, sample_rate=float(sr), num_channels=2,
                       buffer_size=min(RENDER_BLOCK, nframes), reset=reset)
            y = np.asarray(y, dtype=np.float32).T
        if y.shape[1] == 1:
            y = np.repeat(y, 2, axis=1)
        elif y.shape[1] > 2:
            y = y[:, :2]                       # multi-out instruments: the main stereo pair
        if len(y) != nframes:
            out = np.zeros((nframes, 2), np.float32)
            out[:min(nframes, len(y))] = y[:nframes]
            y = out
        return np.ascontiguousarray(y, dtype=np.float32)

    def reset(self):
        """Clear voices, tails and internal buffers. Call on the main thread (a VST3 is reloaded)."""
        with self.lock:
            self.p.reset()               # Vst2Plugin.reset() / pedalboard Plugin.reset()

    def set_offline(self, on: bool):
        if self.format == "VST2":
            self.p.offline = on

    def get_state(self) -> bytes:
        return self.p.get_state() if self.format == "VST2" else bytes(self.p.raw_state)

    def set_state(self, data: bytes):
        if self.format == "VST2":
            self.p.set_state(data)
        else:
            self.p.raw_state = data

    def close(self):
        if self.format == "VST2" and self.p is not None:
            self.p.close()
        self.p = None


def all_off(ch: int) -> list[bytes]:
    """All notes off + all sound off + sustain off + pressure 0 on one channel."""
    c = (ch - 1) & 0x0F
    return [bytes([0xB0 | c, 64, 0]), bytes([0xD0 | c, 0]), bytes([0xB0 | c, 123, 0]), bytes([0xB0 | c, 120, 0])]


class InstrumentHost:
    def __init__(self):
        self.slot: Slot | None = None
        self.inst: InstrumentPlugin | None = None
        self.error = ""
        self.sr = 48000.0
        self.live = True                 # the audio output may pull blocks (off while the engine renders)
        self._pending: deque[bytes] = deque()
        self._peak = np.zeros(2, np.float32)
        self._lock = threading.RLock()

    # ---- identity / persistence ------------------------------------------
    @property
    def loaded(self) -> bool:
        return self.inst is not None

    @property
    def name(self) -> str:
        return self.slot.name if self.slot else ""

    def sync_state(self):
        if self.slot is None or self.inst is None:
            return
        try:
            with self.inst.lock:
                self.slot.state = base64.b64encode(self.inst.get_state()).decode("ascii")
        except Exception:  # noqa: BLE001
            pass

    def to_json(self, sync: bool = True) -> str:
        if sync:
            self.sync_state()
        return json.dumps(asdict(self.slot)) if self.slot else ""

    def from_json(self, text: str, sr: float) -> str:
        """Replace the instrument (kept if identical). Returns a load error or ""."""
        try:
            d = json.loads(text) if text else None
        except ValueError:
            d = None
        slot = None
        if isinstance(d, dict):
            known = set(Slot.__dataclass_fields__)
            try:
                slot = Slot(**{k: v for k, v in d.items() if k in known})
            except TypeError:
                slot = None
        if slot is None:
            self.clear()
            return ""
        cur = self.slot
        if cur is not None and self.inst is not None and (cur.key, cur.state) == (slot.key, slot.state):
            return self.error
        self._set(slot, sr)
        return self.error

    # ---- loading ---------------------------------------------------------
    def set_plugin(self, info: PluginInfo, sr: float) -> str:
        self._set(Slot.from_info(info), sr)
        return self.error

    def reload(self, sr: float) -> str:
        if self.slot is not None:
            self._set(self.slot, sr)
        return self.error

    def _set(self, slot: Slot, sr: float):
        with self._lock:
            self._unload()
            self.slot, self.sr, self.error = slot, float(sr), ""
            if slot.format == "VST3" and not pedalboard_available():
                self.error = "VST3 support (pedalboard) is not available"
                return
            try:
                self.inst = InstrumentPlugin(slot, sr)
            except Exception as e:  # noqa: BLE001
                self.error = str(e) or type(e).__name__

    def _unload(self):
        inst, self.inst = self.inst, None
        if inst is not None:
            with inst.lock:
                try:
                    inst.close()
                except Exception:  # noqa: BLE001
                    pass

    def clear(self):
        with self._lock:
            self._unload()
            self.slot = None
            self.error = ""

    # ---- live playing (keyboard, audition) ---------------------------------
    def send(self, data: bytes):
        self._pending.append(bytes(data))

    def note_on(self, ch: int, note: int, vel: int):
        self.send(bytes([0x90 | ((ch - 1) & 0x0F), note & 0x7F, vel & 0x7F]))

    def note_off(self, ch: int, note: int):
        self.send(bytes([0x80 | ((ch - 1) & 0x0F), note & 0x7F, 0]))

    def panic(self):
        for ch in range(1, 17):
            for m in all_off(ch):
                self.send(m)

    def render_live(self, frames: int, sr: float) -> np.ndarray | None:
        """Called from the audio output callback. Never blocks: returns None if the plugin is busy."""
        inst = self.inst
        if inst is None or not self.live:
            self._pending.clear()
            return None
        if not inst.lock.acquire(blocking=False):
            return None
        try:
            msgs = []
            while self._pending:
                msgs.append((0, self._pending.popleft()))
            y = inst.render(msgs, frames, sr, realtime=True)
        except Exception:  # noqa: BLE001 - never break the audio callback
            return None
        finally:
            inst.lock.release()
        if not np.all(np.isfinite(y)):
            return None
        np.maximum(self._peak, np.abs(y).max(axis=0), out=self._peak)
        return y

    def read_peaks(self) -> np.ndarray:
        p = self._peak.copy()
        self._peak[:] = 0
        return p


HOST = InstrumentHost()


# ----------------------------------------------------------------------
# offline take rendering (used by the sampling engine and the test note)
# ----------------------------------------------------------------------
class TakeRenderer:
    """Renders one take as a timeline of blocks. Events are absolute frames from the take start."""

    def __init__(self, inst: InstrumentPlugin, sr: int, stop=lambda: False, realtime: bool = False):
        self.inst = inst
        self.sr = int(sr)
        self.stop = stop
        self.realtime = realtime
        self.chunks: list[np.ndarray] = []
        self.pos = 0
        self._t0 = None

    def _pace(self, frames_after: int):
        if not self.realtime:
            return
        import time
        if self._t0 is None:
            self._t0 = time.perf_counter() - self.pos / self.sr
        ahead = self._t0 + frames_after / self.sr - time.perf_counter()
        if ahead > 0:
            time.sleep(ahead)

    def settle(self, midi: list[bytes], seconds: float, reset: bool = False) -> bool:
        """Render and discard (between takes: clear tails, let CC/program changes take effect)."""
        n = max(RENDER_BLOCK, int(seconds * self.sr))
        events = [(0, m) for m in midi]
        first = True
        for pos in range(0, n, 4096):
            if self.stop():
                return False
            k = min(4096, n - pos)
            with self.inst.lock:
                self.inst.render(events if first else [], k, self.sr, reset=reset and first)
            first = False
            if self.realtime:
                import time
                time.sleep(k / self.sr)
        return True

    def render(self, events: list[tuple[int, bytes]], until: int, block: int = 4096) -> bool:
        """Render (and keep) from the current position up to frame `until`."""
        events = sorted(events, key=lambda e: e[0])
        while self.pos < until:
            if self.stop():
                return False
            k = min(block, until - self.pos)
            chunk_ev = [(f - self.pos, d) for f, d in events if self.pos <= f < self.pos + k]
            self._pace(self.pos + k)
            with self.inst.lock:
                y = self.inst.render(chunk_ev, k, self.sr)
            self.chunks.append(y)
            self.pos += k
        return True

    def render_until_silent(self, events: list[tuple[int, bytes]], silence_db: float, max_frames: int) -> bool:
        """Keep rendering after note-off until the output stays below silence_db for 0.15 s (or max_frames)."""
        thr = 10 ** (silence_db / 20)
        block = 1024
        start = self.pos
        need = int(0.15 * self.sr)
        min_frames = int(0.05 * self.sr)
        quiet = 0
        while self.pos - start < max_frames:
            if not self.render(events, self.pos + block, block):
                return False
            y = self.chunks[-1]
            rms = float(np.sqrt(np.mean(np.square(y)))) if len(y) else 0.0
            quiet = quiet + len(y) if rms < thr else 0
            if quiet >= need and self.pos - start >= min_frames:
                break
        return True

    def audio(self) -> np.ndarray:
        if not self.chunks:
            return np.zeros((0, 2), np.float32)
        return np.concatenate(self.chunks, axis=0)
