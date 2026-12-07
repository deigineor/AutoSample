"""Shared test setup.

sounddevice loads and initializes PortAudio on import. CI runners have no
sound server (and Linux ones may lack libportaudio2), so the import fails
there. The tests never touch real audio devices, so a stub module lets the
modules that import sounddevice at the top (autosample.audio, via
autosample.engine) load without a sound system.
"""

import sys
import types

try:
    import sounddevice  # noqa: F401
except Exception:  # OSError (no PortAudio) or sounddevice.PortAudioError (no sound server)
    sys.modules.pop("sounddevice", None)
    sys.modules["sounddevice"] = types.ModuleType("sounddevice")
