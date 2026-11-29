import json

import numpy as np

from autosample import dsp
from autosample.fxchain import FxHost, Slot
from autosample.plugins import Catalog, PluginInfo, make_key, pe_exports_vst
from autosample.settings import Settings


def _info(name, fmt="VST3", path="C:/x/p.vst3"):
    return PluginInfo(make_key(fmt, path), path, name, fmt)


def test_noise_filter_matches_denoisers_only():
    for n in ("Brusfri", "ERA 6 Noise Remover", "RX 10 Voice De-noise", "dxRevive Pro", "NoiseGate", "Clarity1"):
        assert _info(n).is_noise, n
    for n in ("DX7 V", "Pro-Q 3", "Humanizer", "Valhalla Room"):
        assert not _info(n).is_noise, n


def test_pe_check_rejects_non_plugins(tmp_path):
    f = tmp_path / "fake.dll"
    f.write_bytes(b"MZ" + b"\0" * 200)
    assert not pe_exports_vst(str(f))
    assert not pe_exports_vst(str(tmp_path / "missing.dll"))


def test_catalog_add_result_replaces_plugins_of_a_file():
    c = Catalog()
    p = _info("A")
    c.add_result(p.path, [vars(p)], None, 1.0)
    assert c.effects()[0].name == "A"
    c.add_result(p.path, None, "crashed", 2.0)
    assert not c.plugins and c.failed() == {p.path: "crashed"}


def test_chain_json_roundtrip_without_loading():
    h = FxHost()
    h.slots = [Slot("k", "Missing", "VST2", "C:/nope/missing.dll", enabled=False, state="AAEC")]
    text = json.dumps([vars(s) for s in h.slots])
    h2 = FxHost()
    errors = h2.from_json(text, 48000)
    assert len(errors) == 1 and "Missing" in errors[0]          # file is gone: reported, slot kept
    assert h2.slots[0].state == "AAEC" and not h2.slots[0].enabled
    assert h2.active() == []
    assert h2.from_json("not json", 48000) == [] and h2.slots == []


def test_dsp_runs_fx_before_trimming():
    sr = 48000
    x = np.zeros((sr, 1), np.float32)
    x[sr // 2:] = 0.5
    calls = []

    def fx(a, rate):
        calls.append(len(a))
        return a * 0.5, ["warn"]

    y, info = dsp.process(x, sr, Settings(remove_dc=False, fade_in_ms=0, fade_out_ms=0), sr // 2, sr - 100, fx=fx)
    assert calls == [sr]                       # whole take, pre-roll included
    assert info["fx_warnings"] == ["warn"]
    assert abs(float(y.max()) - 0.25) < 1e-6


class _FakeInst:
    def __init__(self):
        import threading
        self.lock = threading.Lock()
        self.calls = 0

    def process(self, x, sr, reset=True):
        self.calls += 1
        return x * 0.0


def test_open_editor_gets_live_input_but_monitor_stays_dry():
    h = FxHost()
    s = Slot("k", "P", "VST2", "p.dll")
    h.slots, h.instances = [s], {s.id: _FakeInst()}
    x = np.ones((256, 2), np.float32)
    assert h.process_live(x, 48000) is x and h.instances[s.id].calls == 0   # nothing open, not live
    h.listening.add(s.id)
    y = h.process_live(x, 48000)
    assert h.instances[s.id].calls == 1 and np.array_equal(y, x)           # plugin fed, output dry
    h.live = True
    assert not h.process_live(x, 48000).any()                               # "hear the chain": wet
