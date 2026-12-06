"""Audio plugin catalog: finding VST2/VST3 files, scanning them out of process, caching the results.

Scanning instantiates every plugin, and a buggy plugin can crash or hang the process that loads it,
so — like a DAW — the scan runs in child processes (`main.py --scan-plugins <list> <out>`). A child
writes one JSON line per plugin; if it dies or stops making progress, the parent marks the plugin
it was on as failed and starts a new child for the rest of the list."""
from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .settings import config_dir

CATALOG_VERSION = 1
SCAN_TIMEOUT_S = 45          # no progress from a scanner child for this long -> the plugin hangs
SCAN_WORKERS = max(2, min(6, (os.cpu_count() or 4) // 2))

# "Noise reduction" quick filter: substrings, plus short tokens that must be whole words
_NOISE_RE = re.compile(r"nois|brusfri|clean|restor|hiss|clarity|revive|fenrir|de-?hum|declick|"
                       r"\b(rx\d*|nr|hum|gate)\b", re.I)


@dataclass
class PluginInfo:
    key: str                 # unique id: "<format>|<path>|<sub-plugin name>"
    path: str
    name: str
    format: str              # "VST3" | "VST2"
    sub: str = ""            # plugin name inside a multi-plugin VST3 file
    vendor: str = ""
    category: str = ""
    instrument: bool = False
    load_path: str = ""      # path actually passed to the loader (inner binary of some VST3 bundles)

    @property
    def is_instrument_like(self) -> bool:
        return self.instrument or self.category.lower().split("|")[0] == "instrument"

    @property
    def is_noise(self) -> bool:
        return bool(_NOISE_RE.search(f"{self.name} {self.category} {Path(self.path).stem}"))


def make_key(fmt: str, path: str, sub: str = "") -> str:
    return f"{fmt}|{os.path.normcase(os.path.abspath(path))}|{sub}"


# ----------------------------------------------------------------------
# where plugins live
# ----------------------------------------------------------------------
def default_dirs() -> list[str]:
    out: list[str] = []
    if sys.platform == "win32":
        cpf = os.environ.get("CommonProgramFiles", r"C:\Program Files\Common Files")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        local = os.environ.get("LOCALAPPDATA", "")
        out += [os.path.join(cpf, "VST3"), os.path.join(local, "Programs", "Common", "VST3") if local else "",
                os.path.join(pf, "VSTPlugins"), os.path.join(pf, "Steinberg", "VSTPlugins"),
                os.path.join(cpf, "VST2"), os.path.join(cpf, "Steinberg", "VST2"), os.path.join(pf, "VST2")]
        try:
            import winreg
            for hive, sub in ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\VST"), (winreg.HKEY_CURRENT_USER, r"SOFTWARE\VST")):
                try:
                    with winreg.OpenKey(hive, sub) as k:
                        out.append(winreg.QueryValueEx(k, "VSTPluginsPath")[0])
                except OSError:
                    pass
        except ImportError:
            pass
    else:
        home = str(Path.home())
        out += [os.path.join(home, ".vst3"), "/usr/lib/vst3", "/usr/local/lib/vst3",
                os.path.join(home, ".vst"), "/usr/lib/vst", "/usr/local/lib/vst"]
    seen, res = set(), []
    for d in out:
        if d and os.path.isdir(d):
            n = os.path.normcase(os.path.abspath(d))
            if n not in seen:
                seen.add(n)
                res.append(d)
    return res


def pe_exports_vst(path: str) -> bool:
    """Cheap check without loading the DLL: is it 64-bit and does it export a VST2 entry point?
    Plugin folders are full of helper DLLs, and loading random DLLs is slow and risky."""
    try:
        with open(path, "rb") as f:
            def rd(off, n):
                f.seek(off)
                b = f.read(n)
                if len(b) != n:
                    raise ValueError
                return b
            if rd(0, 2) != b"MZ":
                return False
            pe = struct.unpack("<I", rd(0x3C, 4))[0]
            if rd(pe, 4) != b"PE\0\0":
                return False
            machine, nsec = struct.unpack("<HH", rd(pe + 4, 4))
            if machine != 0x8664:                         # x64 only
                return False
            opt_size = struct.unpack("<H", rd(pe + 20, 2))[0]
            opt = pe + 24
            if struct.unpack("<H", rd(opt, 2))[0] != 0x20B:
                return False
            exp_rva, exp_size = struct.unpack("<II", rd(opt + 112, 8))
            if not exp_rva:
                return False
            secs = []
            for i in range(nsec):
                s = rd(opt + opt_size + 40 * i, 40)
                vsize, va, rsize, raw = struct.unpack("<IIII", s[8:24])
                secs.append((va, max(vsize, rsize), raw))

            def off(rva):
                for va, size, raw in secs:
                    if va <= rva < va + size:
                        return rva - va + raw
                raise ValueError

            e = rd(off(exp_rva), 40)
            n_names, names_rva = struct.unpack("<I", e[24:28])[0], struct.unpack("<I", e[32:36])[0]
            if n_names > 100000:
                return False
            ptrs = struct.unpack(f"<{n_names}I", rd(off(names_rva), 4 * n_names)) if n_names else ()
            for p in ptrs:
                name = rd(off(p), 16).split(b"\0")[0]
                if name in (b"VSTPluginMain", b"main", b"main_plugin"):
                    return True
    except (OSError, ValueError, struct.error):
        return False
    return False


def find_candidates(dirs: list[str]) -> list[tuple[str, str]]:
    """[(format, path)] for every VST3 bundle/file and every VST2 library under dirs."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    vst2_ext = ".dll" if sys.platform == "win32" else ".so"

    def add(fmt, p):
        k = os.path.normcase(os.path.abspath(p))
        if k not in seen:
            seen.add(k)
            out.append((fmt, p))

    for d in dirs:
        for root, subdirs, files in os.walk(d):
            for sd in list(subdirs):
                if sd.lower().endswith(".vst3"):
                    add("VST3", os.path.join(root, sd))
                    subdirs.remove(sd)                    # do not descend into bundles
            for fn in files:
                low = fn.lower()
                p = os.path.join(root, fn)
                if low.endswith(".vst3"):
                    add("VST3", p)
                elif low.endswith(vst2_ext):
                    if sys.platform != "win32" or pe_exports_vst(p):
                        add("VST2", p)
    return out


def vst3_inner_binary(bundle: str) -> str | None:
    if not os.path.isdir(bundle):
        return None
    arch = "x86_64-win" if sys.platform == "win32" else "x86_64-linux"
    d = os.path.join(bundle, "Contents", arch)
    if os.path.isdir(d):
        for fn in os.listdir(d):
            if fn.lower().endswith(".vst3" if sys.platform == "win32" else ".so"):
                return os.path.join(d, fn)
    return None


# ----------------------------------------------------------------------
# scanning one file (runs inside the child process)
# ----------------------------------------------------------------------
def scan_file(fmt: str, path: str) -> list[dict]:
    if fmt == "VST2":
        from .vst2 import Vst2Plugin
        p = Vst2Plugin(path)
        try:
            if p.is_shell:
                raise RuntimeError("VST2 shell plugins (e.g. Waves) are not supported — use the VST3 version")
            return [asdict(PluginInfo(make_key("VST2", path), path, p.name, "VST2", vendor=p.vendor,
                                      category="Synth" if p.is_synth else "Fx", instrument=p.is_synth,
                                      load_path=path))]
        finally:
            p.close()

    import pedalboard
    errors = []
    def info(pl, load_path, sub=""):
        return asdict(PluginInfo(make_key("VST3", path, sub), path, pl.name or sub, "VST3", sub=sub,
                                 vendor=getattr(pl, "manufacturer_name", "") or "",
                                 category=getattr(pl, "category", "") or "",
                                 instrument=bool(getattr(pl, "is_instrument", False))
                                 and not bool(getattr(pl, "is_effect", True)),
                                 load_path=load_path))

    for load_path in (path, vst3_inner_binary(path)):
        if not load_path:
            continue
        try:
            return [info(pedalboard.VST3Plugin(load_path), load_path)]     # the common single-plugin file
        except Exception as e:  # noqa: BLE001
            if "plugin_name" not in str(e):
                errors.append(str(e))
                continue
        # a file with several plugins inside: pedalboard asks for plugin_name
        names = pedalboard.VST3Plugin.get_plugin_names_for_file(load_path)
        return [info(pedalboard.VST3Plugin(load_path, plugin_name=nm), load_path, nm) for nm in names]
    raise RuntimeError(errors[-1] if errors else "could not load")


def worker_main(list_file: str, out_file: str):
    """Entry point of a scanner child process."""
    items = json.loads(Path(list_file).read_text(encoding="utf-8"))
    with open(out_file, "a", encoding="utf-8") as out:
        for fmt, path in items:
            out.write(json.dumps({"start": path}) + "\n")
            out.flush()
            try:
                res = scan_file(fmt, path)
                out.write(json.dumps({"done": path, "plugins": res}) + "\n")
            except BaseException as e:  # noqa: BLE001
                out.write(json.dumps({"done": path, "error": str(e)[:300] or type(e).__name__}) + "\n")
            out.flush()
    os._exit(0)     # skip plugin static destructors, some crash on exit


def _child_cmd(list_file: str, out_file: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--scan-plugins", list_file, out_file]
    main = str(Path(__file__).resolve().parent.parent / "main.py")
    return [sys.executable, main, "--scan-plugins", list_file, out_file]


# ----------------------------------------------------------------------
# catalog (cache of scan results)
# ----------------------------------------------------------------------
@dataclass
class Catalog:
    plugins: dict[str, PluginInfo] = field(default_factory=dict)       # key -> info
    files: dict[str, dict] = field(default_factory=dict)              # path -> {"mtime", "error"?}
    extra_dirs: list[str] = field(default_factory=list)

    @staticmethod
    def path() -> Path:
        return config_dir() / "plugins.json"

    @classmethod
    def load(cls) -> "Catalog":
        c = cls()
        try:
            d = json.loads(cls.path().read_text(encoding="utf-8"))
            if d.get("version") != CATALOG_VERSION:
                return c
            known = {f.name for f in PluginInfo.__dataclass_fields__.values()}
            for k, v in d.get("plugins", {}).items():
                c.plugins[k] = PluginInfo(**{a: b for a, b in v.items() if a in known})
            c.files = d.get("files", {})
            c.extra_dirs = list(d.get("extra_dirs", []))
        except Exception:  # noqa: BLE001
            pass
        return c

    def save(self):
        p = self.path()
        p.parent.mkdir(parents=True, exist_ok=True)
        d = {"version": CATALOG_VERSION, "plugins": {k: asdict(v) for k, v in self.plugins.items()},
             "files": self.files, "extra_dirs": self.extra_dirs}
        p.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")

    def dirs(self) -> list[str]:
        return default_dirs() + [d for d in self.extra_dirs if os.path.isdir(d)]

    def effects(self) -> list[PluginInfo]:
        return sorted((p for p in self.plugins.values() if not p.instrument),
                      key=lambda p: (p.name.lower(), p.format))

    def instruments(self) -> list[PluginInfo]:
        """Instruments, including VST3 synths that also declare an audio input (pedalboard then calls them effects)."""
        return sorted((p for p in self.plugins.values() if p.is_instrument_like),
                      key=lambda p: (p.name.lower(), p.format))

    def all(self) -> list[PluginInfo]:
        return sorted(self.plugins.values(), key=lambda p: (p.name.lower(), p.format))

    def failed(self) -> dict[str, str]:
        return {p: f["error"] for p, f in self.files.items() if f.get("error")}

    def add_result(self, path: str, plugins: list[dict] | None, error: str | None, mtime: float):
        for k in [k for k, v in self.plugins.items() if os.path.normcase(v.path) == os.path.normcase(path)]:
            del self.plugins[k]
        self.files[path] = {"mtime": mtime} | ({"error": error} if error else {})
        known = {f for f in PluginInfo.__dataclass_fields__}
        for d in plugins or []:
            info = PluginInfo(**{a: b for a, b in d.items() if a in known})
            self.plugins[info.key] = info


def _mtime(p: str) -> float:
    try:
        return os.path.getmtime(p)
    except OSError:
        return 0.0


class Scanner:
    """Scans in background threads + child processes. Poll `state()` from the UI."""

    def __init__(self, catalog: Catalog, full: bool = False, retry_failed: bool = False):
        self.catalog = catalog
        self.full = full
        self.retry_failed = retry_failed
        self._lock = threading.Lock()
        self.total = 0
        self.done = 0
        self.current: set[str] = set()
        self.finished = False
        self.cancelled = False
        self.found = 0
        self._procs: list[subprocess.Popen] = []
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def cancel(self):
        self.cancelled = True
        for p in list(self._procs):
            try:
                p.kill()
            except Exception:  # noqa: BLE001
                pass

    def state(self) -> tuple[int, int, list[str], bool]:
        with self._lock:
            return self.done, self.total, sorted(self.current), self.finished

    # ------------------------------------------------------------------
    def _run(self):
        try:
            cands = find_candidates(self.catalog.dirs())
            present = {os.path.normcase(p) for _, p in cands}
            # forget plugins whose files are gone
            for k in [k for k, v in self.catalog.plugins.items() if os.path.normcase(v.path) not in present]:
                del self.catalog.plugins[k]
            for p in [p for p in self.catalog.files if os.path.normcase(p) not in present]:
                del self.catalog.files[p]
            todo = []
            for fmt, p in cands:
                f = self.catalog.files.get(p)
                if self.full or f is None or abs(f.get("mtime", 0) - _mtime(p)) > 1 \
                        or (self.retry_failed and f.get("error")):
                    todo.append((fmt, p))
            with self._lock:
                self.total = len(todo)
            if todo:
                chunks = [todo[i::SCAN_WORKERS] for i in range(SCAN_WORKERS)]
                threads = [threading.Thread(target=self._work, args=(c,), daemon=True) for c in chunks if c]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            self.catalog.save()
        finally:
            with self._lock:
                self.finished = True

    def _work(self, items: list[tuple[str, str]]):
        tmp = Path(tempfile.mkdtemp(prefix="as_scan_"))
        remaining = list(items)
        n = 0
        while remaining and not self.cancelled:
            n += 1
            lst, out = tmp / f"list{n}.json", tmp / f"out{n}.jsonl"
            lst.write_text(json.dumps(remaining), encoding="utf-8")
            out.write_text("", encoding="utf-8")
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            proc = subprocess.Popen(_child_cmd(str(lst), str(out)), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
            self._procs.append(proc)
            pos, cur, last_progress, buf = 0, None, time.time(), ""
            while True:
                exited = proc.poll() is not None
                with open(out, encoding="utf-8") as f:
                    f.seek(pos)
                    chunk = f.read()
                    pos = f.tell()
                if chunk:
                    last_progress = time.time()
                    buf += chunk
                    *lines, buf = buf.split("\n")
                    for line in lines:
                        cur = self._handle(line, cur, remaining)
                if exited:
                    break
                if self.cancelled:
                    proc.kill()
                    break
                if cur and time.time() - last_progress > SCAN_TIMEOUT_S:
                    proc.kill()
                    proc.wait()
                    self._finish(cur, None, f"timed out after {SCAN_TIMEOUT_S} s", remaining)
                    cur = None
                    break
                time.sleep(0.1)
            self._procs.remove(proc)
            if cur:                                      # the child died on this plugin
                self._finish(cur, None, "the plugin crashed the scanner", remaining)
        try:
            for p in tmp.iterdir():
                p.unlink()
            tmp.rmdir()
        except OSError:
            pass

    def _handle(self, line: str, cur, remaining):
        try:
            d = json.loads(line)
        except ValueError:
            return cur
        if "start" in d:
            with self._lock:
                self.current.add(d["start"])
            return d["start"]
        if "done" in d:
            self._finish(d["done"], d.get("plugins"), d.get("error"), remaining)
            return None
        return cur

    def _finish(self, path, plugins, error, remaining):
        with self._lock:
            self.catalog.add_result(path, plugins, error, _mtime(path))
            self.current.discard(path)
            self.done += 1
            self.found += len(plugins or [])
            for i, (_, p) in enumerate(remaining):
                if p == path:
                    del remaining[i]
                    break
            if self.done % 25 == 0:       # keep progress if the app is closed mid-scan
                try:
                    self.catalog.save()
                except OSError:
                    pass


def scan_single(path: str) -> list[PluginInfo]:
    """Scan one user-chosen file in a child process (blocking). Raises RuntimeError on failure."""
    fmt = "VST3" if path.lower().endswith(".vst3") else "VST2"
    tmp = Path(tempfile.mkdtemp(prefix="as_scan_"))
    lst, out = tmp / "list.json", tmp / "out.jsonl"
    lst.write_text(json.dumps([(fmt, path)]), encoding="utf-8")
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        subprocess.run(_child_cmd(str(lst), str(out)), timeout=SCAN_TIMEOUT_S * 2, creationflags=flags,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"timed out after {SCAN_TIMEOUT_S * 2} s") from None
    lines = out.read_text(encoding="utf-8").splitlines() if out.exists() else []
    for line in lines:
        d = json.loads(line)
        if "done" in d:
            if d.get("error"):
                raise RuntimeError(d["error"])
            return [PluginInfo(**d2) for d2 in d.get("plugins", [])]
    raise RuntimeError("the plugin crashed the scanner")
