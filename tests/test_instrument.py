import ctypes
import threading

import numpy as np

from autosample.engine import Job, SamplingEngine
from autosample.instrument import InstrumentHost, TakeRenderer, all_off
from autosample.settings import Settings
from autosample.vst2 import VstMidiEvent, _vst_events

SR = 48000


class FakeSynth:
    """Stands in for InstrumentPlugin: a sine while a note is held, logs every MIDI event it gets."""

    format = "VST3"

    def __init__(self):
        self.lock = threading.Lock()
        self.note = None
        self.t = 0
        self.events = []          # (absolute frame, bytes)
        self.resets = 0

    def render(self, midi, nframes, sr, reset=False, realtime=False):
        if reset:
            self.resets += 1
            self.note = None
        out = np.zeros((nframes, 2), np.float32)
        evs = sorted(midi, key=lambda e: e[0])
        k = 0
        for i in range(nframes):
            while k < len(evs) and evs[k][0] <= i:
                d = evs[k][1]
                self.events.append((self.t + i, d))
                if d[0] & 0xF0 == 0x90 and d[2] > 0:
                    self.note = d[1]
                elif d[0] & 0xF0 == 0x80 or (d[0] & 0xF0 == 0xB0 and d[1] in (120, 123)):
                    self.note = None
                k += 1
            if self.note is not None:
                out[i] = 0.5 * np.sin(2 * np.pi * 440 * (self.t + i) / sr)
        self.t += nframes
        return out

    def set_offline(self, on):
        pass


def _engine(s, synth):
    return SamplingEngine(s, audio=None, midi=None, jobs=[], existing={}, instrument=synth)


def _settings(**kw):
    s = Settings(source="vsti", sample_rate=SR, preroll_ms=100, hold_s=0.5, release_mode="fixed",
                 release_s=0.2, gap_ms=0, midi_channel=3)
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_capture_timeline_is_sample_accurate():
    synth = FakeSynth()
    raw, on, off = _engine(_settings(), synth)._capture_vsti(Job(None, 69, 100, 1), 3)
    assert on == int(0.1 * SR) and off == on + int(0.5 * SR)
    assert raw.shape == (off + int(0.2 * SR), 2)
    sound = np.nonzero(np.abs(raw[:, 0]) > 1e-6)[0]
    assert on <= sound[0] <= on + 2 and off - 3 <= sound[-1] < off
    status = [d[0] for _, d in synth.events]
    assert 0x92 in status and 0x82 in status            # MIDI channel 3
    assert synth.resets == 1                             # only the first take resets the plugin


def test_mono_and_release_until_silence():
    synth = FakeSynth()
    s = _settings(vsti_stereo=False, release_mode="silence", release_max_s=5.0, silence_db=-60)
    raw, on, off = _engine(s, synth)._capture_vsti(Job(None, 60, 127, 1), 1)
    assert raw.shape[1] == 1
    tail = (len(raw) - off) / SR
    assert 0.15 <= tail < 0.5                            # stops shortly after the sound does, not at max


def test_swell_ramps_pressure_to_target():
    synth = FakeSynth()
    s = _settings(swell_on=True, swell_source="aftertouch", swell_from=10, swell_to=120,
                  swell_delay_s=0.1, swell_ramp_s=0.3)
    _engine(s, synth)._capture_vsti(Job(None, 60, 127, 1, None, "swell"), 1)
    at = [d[1] for _, d in synth.events if d[0] == 0xD0]
    ramp = at[at.index(10):]
    assert ramp[0] == 10 and 120 in ramp
    peak_i = ramp.index(120)
    assert all(a <= b for a, b in zip(ramp[:peak_i], ramp[1:peak_i + 1]))
    assert ramp[-1] == 0                                  # pressure released after note-off


def test_stop_aborts_take():
    synth = FakeSynth()
    eng = _engine(_settings(hold_s=5.0), synth)
    eng._stop = True
    assert eng._capture_vsti(Job(None, 60, 100, 1), 1) is None


def test_renderer_events_land_in_the_right_block():
    synth = FakeSynth()
    r = TakeRenderer(synth, SR)
    r.render([(5000, bytes([0x90, 60, 100])), (9000, bytes([0x80, 60, 0]))], 12000, block=4096)
    assert [f for f, _ in synth.events] == [5000, 9000]
    assert len(r.audio()) == 12000


def test_all_off_messages():
    msgs = all_off(16)
    assert bytes([0xBF, 123, 0]) in msgs and bytes([0xBF, 120, 0]) in msgs


def test_host_live_queue_and_json_roundtrip():
    h = InstrumentHost()
    assert h.to_json() == "" and h.render_live(64, SR) is None
    h.inst = FakeSynth()
    h.note_on(1, 69, 100)
    y = h.render_live(256, SR)
    assert y is not None and np.abs(y).max() > 0.1 and h.read_peaks().max() > 0.1
    h.live = False
    assert h.render_live(256, SR) is None


def test_vst2_event_block_layout():
    assert ctypes.sizeof(VstMidiEvent) == 32
    block, evs = _vst_events([(3, bytes([0x90, 60, 100])), (7, bytes([0xD0, 5]))], realtime=False)
    assert block.numEvents == 2
    first = VstMidiEvent.from_address(block.events[0])
    assert first.deltaFrames == 3 and first.midiData[:3] == bytes([0x90, 60, 100])
    assert VstMidiEvent.from_address(block.events[1]).midiData[:2] == bytes([0xD0, 5])
