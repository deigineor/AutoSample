"""Effect chain: an ordered list of VST2/VST3 plugins applied to every recorded take.

The chain is stored in Settings.fx_chain as JSON (plugin identity + enabled flag + plugin state),
so it travels with presets. Live plugin instances are kept in a module-level host that survives
the main window being rebuilt (language switch)."""
from __future__ import annotations

import base64
import json
import threading
import uuid
from dataclasses import asdict, dataclass, field

import numpy as np

from .plugins import PluginInfo


@dataclass
class Slot:
    key: str
    name: str
    format: str
    path: str
    sub: str = ""
    load_path: str = ""
    enabled: bool = True
    state: str = ""            # base64 of the plugin's own state blob
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    @classmethod
    def from_info(cls, info: PluginInfo) -> "Slot":
        return cls(info.key, info.name, info.format, info.path, info.sub, info.load_path or info.path)


def pedalboard_available() -> bool:
    try:
        import pedalboard  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


class LoadedPlugin:
    """Uniform wrapper over a pedalboard VST3 plugin and our own VST2 host."""

    def __init__(self, slot: Slot, sr: float):
        self.format = slot.format
        self.lock = threading.Lock()
        self.editor_open = False
        if slot.format == "VST2":
            from .vst2 import Vst2Plugin
            self.p = Vst2Plugin(slot.load_path or slot.path, sr)
        else:
            import pedalboard
            path = slot.load_path or slot.path
            self.p = pedalboard.load_plugin(path, plugin_name=slot.sub) if slot.sub else pedalboard.load_plugin(path)
        if slot.state:
            try:
                self.set_state(base64.b64decode(slot.state))
            except Exception:  # noqa: BLE001 - a stale/foreign state must not block loading
                pass

    @property
    def has_editor(self) -> bool:
        return self.p.has_editor if self.format == "VST2" else True

    def process(self, x: np.ndarray, sr: float, reset: bool = True) -> np.ndarray:
        """x: (frames, channels) float32 -> same shape."""
        if self.format == "VST2":
            return self.p.process(x, sr, reset=reset)
        nch = x.shape[1]
        try:
            y = self.p.process(np.ascontiguousarray(x.T), float(sr), buffer_size=512, reset=reset)
        except Exception:  # noqa: BLE001 - e.g. a stereo-only plugin refusing a mono bus
            if nch != 1:
                raise
            y = self.p.process(np.ascontiguousarray(np.repeat(x.T, 2, axis=0)), float(sr), buffer_size=512, reset=reset)
        y = np.asarray(y, dtype=np.float32)
        if y.shape[0] == nch:
            out = y.T
        elif nch == 1:
            out = y.mean(axis=0, keepdims=True).T
        else:
            out = np.repeat(y[:1], nch, axis=0).T
        n = x.shape[0]
        if out.shape[0] != n:
            pad = np.zeros((n, nch), np.float32)
            pad[:min(n, out.shape[0])] = out[:n]
            out = pad
        return np.ascontiguousarray(out, dtype=np.float32)

    def get_state(self) -> bytes:
        if self.format == "VST2":
            return self.p.get_state()
        return bytes(self.p.raw_state)

    def set_state(self, data: bytes):
        if self.format == "VST2":
            self.p.set_state(data)
        else:
            self.p.raw_state = data

    def close(self):
        if self.format == "VST2":
            self.p.close()
        self.p = None


class FxHost:
    def __init__(self):
        self.slots: list[Slot] = []
        self.instances: dict[str, LoadedPlugin] = {}
        self.errors: dict[str, str] = {}
        self.enabled = True                  # master switch
        self.live = False                    # process the monitor signal too
        self.listening: set[str] = set()     # slots whose editor is open: they always get the live input
        self.sr = 48000.0
        self._lock = threading.RLock()

    # ---- (de)serialization ---------------------------------------------
    def sync_states(self):
        """Pull current plugin states into the slots (call before saving)."""
        for s in self.slots:
            inst = self.instances.get(s.id)
            if inst is None:
                continue
            try:
                with inst.lock:
                    s.state = base64.b64encode(inst.get_state()).decode("ascii")
            except Exception:  # noqa: BLE001
                pass

    def to_json(self, sync: bool = True) -> str:
        if sync:
            self.sync_states()
        return json.dumps([asdict(s) for s in self.slots]) if self.slots else ""

    def from_json(self, text: str, sr: float) -> list[str]:
        """Replace the chain. Instances whose slot is unchanged are reused. Returns load errors."""
        try:
            raw = json.loads(text) if text else []
        except ValueError:
            raw = []
        known = set(Slot.__dataclass_fields__)
        slots = []
        for d in raw if isinstance(raw, list) else []:
            try:
                slots.append(Slot(**{k: v for k, v in d.items() if k in known}))
            except TypeError:
                continue
        current = json.dumps([asdict(s) for s in self.slots]) if self.slots else ""
        if text == current and abs(sr - self.sr) < 1:
            return list(self.errors.values())
        with self._lock:
            keep = {s.id for s in slots}
            for sid in [i for i in self.instances if i not in keep]:
                self._unload(sid)
            old = {s.id: s for s in self.slots}
            self.slots = slots
            self.sr = sr
            for s in slots:
                o = old.get(s.id)
                if s.id in self.instances and o is not None and (o.key, o.state) == (s.key, s.state):
                    continue
                self._unload(s.id)
                self._load(s)
        return [f"{s.name}: {self.errors[s.id]}" for s in slots if s.id in self.errors]

    # ---- chain editing -------------------------------------------------
    def _load(self, s: Slot) -> bool:
        self.errors.pop(s.id, None)
        if s.format == "VST3" and not pedalboard_available():
            self.errors[s.id] = "VST3 support (pedalboard) is not available"
            return False
        try:
            self.instances[s.id] = LoadedPlugin(s, self.sr)
            return True
        except Exception as e:  # noqa: BLE001
            self.errors[s.id] = str(e) or type(e).__name__
            return False

    def _unload(self, sid: str):
        inst = self.instances.pop(sid, None)
        if inst is not None:
            with inst.lock:
                try:
                    inst.close()
                except Exception:  # noqa: BLE001
                    pass

    def add(self, info: PluginInfo, index: int | None = None) -> Slot:
        s = Slot.from_info(info)
        with self._lock:
            self._load(s)
            self.slots.insert(len(self.slots) if index is None else index, s)
        return s

    def remove(self, sid: str):
        with self._lock:
            self._unload(sid)
            self.slots = [s for s in self.slots if s.id != sid]
            self.errors.pop(sid, None)

    def move(self, sid: str, delta: int):
        with self._lock:
            i = next((k for k, s in enumerate(self.slots) if s.id == sid), None)
            if i is None:
                return
            j = max(0, min(len(self.slots) - 1, i + delta))
            self.slots.insert(j, self.slots.pop(i))

    def reorder(self, ids: list[str]):
        with self._lock:
            by = {s.id: s for s in self.slots}
            self.slots = [by[i] for i in ids if i in by]

    def reload(self, sid: str) -> bool:
        with self._lock:
            s = self.slot(sid)
            if s is None:
                return False
            self._unload(sid)
            return self._load(s)

    def slot(self, sid: str) -> Slot | None:
        return next((s for s in self.slots if s.id == sid), None)

    def active(self) -> list[tuple[Slot, LoadedPlugin]]:
        if not self.enabled:
            return []
        return [(s, self.instances[s.id]) for s in self.slots if s.enabled and s.id in self.instances]

    def summary(self) -> str:
        names = [s.name for s, _ in self.active()]
        return " → ".join(names)

    # ---- processing ----------------------------------------------------
    def process(self, x: np.ndarray, sr: float) -> tuple[np.ndarray, list[str]]:
        """Offline: run a whole take through the chain (plugins reset first, latency compensated)."""
        warnings = []
        with self._lock:
            chain = self.active()
        y = x
        for s, inst in chain:
            try:
                with inst.lock:
                    out = inst.process(y, sr, reset=True)
                if not np.all(np.isfinite(out)):
                    raise RuntimeError("produced NaN/Inf")
                y = out
            except Exception as e:  # noqa: BLE001
                warnings.append(f"{s.name}: {e}")
        return y, warnings

    def process_live(self, x: np.ndarray, sr: float) -> np.ndarray:
        """Audio callback: block-by-block; a plugin busy with offline work is skipped for this block."""
        listening = self.listening
        if not ((self.live and self.enabled) or listening):
            return x
        if not self._lock.acquire(blocking=False):
            return x
        try:
            if self.live and self.enabled:
                chain = self.active()
            else:      # only the plugins being edited get the signal; what we return is the dry input
                chain = [(s, self.instances[s.id]) for s in self.slots
                         if s.id in listening and s.id in self.instances]
        finally:
            self._lock.release()
        y = x
        for _, inst in chain:
            if not inst.lock.acquire(blocking=False):
                continue
            try:
                out = inst.process(y, sr, reset=False)
                if out.shape == y.shape and np.all(np.isfinite(out)):
                    y = out
            except Exception:  # noqa: BLE001
                pass
            finally:
                inst.lock.release()
        return y if (self.live and self.enabled) else x


HOST = FxHost()
