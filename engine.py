# SPDX-License-Identifier: MIT
"""The inferssd server behind InferSSD Studio: finding inferssd and models, settings, and one owned server.

Nothing here touches GTK. The window drives an Engine and receives its events through callbacks,
which run on worker threads; the window hands them to the GTK main loop.
"""

import glob
import json
import os
import re
import signal
import socket
import struct
import subprocess
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

from hub import SHARD, best_projector, is_companion

# Where inferssd's installer puts it: releases, the `current` link to the active one, and downloaded models.
INFERSSD_HOME = Path(os.environ.get("INFERSSD_HOME", Path.home() / ".local/share/inferssd"))
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "inferssd-studio"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "inferssd-studio"
USAGE_DIR = DATA_DIR / "usage"  # the server's usage events, for the Home page's token counts

# A quantization at the end of a model file's name, as its publishers write them.
QUANTIZATION = re.compile(r"[-._]((?:UD-|mixed-)?(?:I?Q\d\w*|BF16|F16|F32|MXFP4\w*)(?:-MXFP4)?)$", re.I)

# Where a ChatML template refuses a system message after the first.
LATE_SYSTEM = re.compile(r"\{\{-?\s*raise_exception\('System message must be at the beginning\.'\)\s*-?\}\}")

# The GGUF architectures whose routed experts inferssd reads from the SSD, for an inferssd that does not say.
SUPPORTED_ARCHITECTURES = frozenset({"deepseek2", "gemma4", "deepseek41", "muse-spark", "qwen4exp", "nemochonk"})
# Prints the architectures an installation streams experts for; one too old to have the name fails instead.
ARCHITECTURES = """import json
from inferssd.launch.typed import SSD_ARCHITECTURES
print(json.dumps(sorted(SSD_ARCHITECTURES)))
"""

# Runs a launch with the installation's own Python: upstream inferssd keeps its launcher as
# inferssd.launch.typed_command.main, older checkouts (the inferssd-gemma4 fork) as `inferssd launch`.
LAUNCH = """import inspect
import sys
from inferssd.launch import typed_command
if "--no-layer-events" in sys.argv and "--no-layer-events" not in inspect.getsource(typed_command):
    sys.argv.remove("--no-layer-events")
if hasattr(typed_command, "main"):
    sys.exit(typed_command.main(sys.argv[1:]))
from inferssd.cli import main
sys.exit(main(["launch"] + sys.argv[1:]))
"""


@dataclass(frozen=True)
class Installation:
    root: Path
    launcher: Path
    resources: Path
    python: Path = None  # the installation's Python; None for a stand-in launcher

    def launch_argv(self):
        """The command that starts a launch; its arguments follow."""
        if self.python is None:
            return [str(self.launcher), "launch"]
        return [str(self.python), "-c", LAUNCH]

    def _described(self, name):
        try:
            return str(json.loads(self.resources.read_text()).get(name) or "")
        except (OSError, ValueError, AttributeError):
            return ""

    def version(self):
        """The engine's release number, or "" when it does not say."""
        return self._described("version")

    def revision(self):
        """The commit the engine was built from, or "" when it does not say."""
        return self._described("revision")

    def released(self):
        """Whether inferssd's installer put it here, so that the installer can update it."""
        return self.launcher.parent.parent.name == "venv"

    def support(self):
        """(architectures whose experts it streams, whether it runs dense models too)."""
        found = _architectures(str(self.python), self.resources.stat().st_mtime_ns) if self.python else None
        return (found, True) if found else (SUPPORTED_ARCHITECTURES, False)

    def gpu_backends(self):
        """The GPU backends the engine was built with: [] for a CPU-only engine, None when it does not say."""
        try:
            return json.loads(self.resources.read_text())["capabilities"]["gpu_backends"]
        except (OSError, ValueError, KeyError, TypeError):
            return None


@lru_cache
def _architectures(python, _changed):
    try:
        result = subprocess.run([python, "-c", ARCHITECTURES], capture_output=True, text=True, timeout=60,
                                stdin=subprocess.DEVNULL)
        return frozenset(json.loads(result.stdout)) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def find_inferssd(chosen=""):
    """The inferssd to run, from the folder chosen in the window, $INFERSSD_DIR, or the installer's
    INFERSSD_HOME/current; None when none of them holds one.

    A folder qualifies when it is an installer release (venv/bin/inferssd) or a source checkout set up as
    inferssd's quick start describes (.venv/bin/inferssd), with its engine-resources.json beside either.
    """
    for folder in (chosen, os.environ.get("INFERSSD_DIR"), INFERSSD_HOME / "current"):
        if folder and (installation := inferssd_at(folder)):
            return installation
    return None


def inferssd_at(folder):
    """The inferssd installation in FOLDER itself, or None."""
    root = Path(folder).expanduser()
    resources = root / "engine-resources.json"
    for launcher in (root / "venv/bin/inferssd", root / ".venv/bin/inferssd"):
        if launcher.is_file() and resources.is_file():
            # For trying the window without a model: a stand-in with the launcher's command line.
            stand_in = os.environ.get("INFERSSD_STUDIO_LAUNCHER")
            if stand_in:
                return Installation(root, Path(stand_in), resources)
            return Installation(root, launcher, resources, launcher.parent / "python")
    return None


@dataclass
class Settings:
    inferssd_dir: str = ""  # empty: find it (see find_inferssd)
    model_dirs: list = field(default_factory=lambda: [str(INFERSSD_HOME / "models")])
    download_dir: str = str(INFERSSD_HOME / "models")
    model: str = ""
    autoload: bool = False  # load the last model when the app starts
    check_updates: bool = False  # ask GitHub for a newer inferssd when the app starts
    theme: str = "system"  # or light, dark
    work_dir: str = ""  # where the connected apps last opened
    port: int = 8080
    context: int = 8192  # 0: as much as inferssd finds memory for
    vision: bool = False  # load the model's projector, for image input
    memory_limit: bool = False
    memory_gib: int = 7
    threads: int = 0  # 0: the launcher chooses for this machine
    headroom_gib: int = 0  # memory the expert cache leaves free; 0: automatic (see Engine.headroom_mib)
    prompt_cache: bool = False
    api_key: str = ""
    drive_map: bool = True  # have the engine record each layer's experts, which the drive map draws
    instructions: str = ""  # what every chat tells the model first
    think: bool = True  # let models that can think do so before they answer
    lan: bool = False
    lan_port: int = 1234

    @classmethod
    def load(cls):
        try:
            values = json.loads((CONFIG_DIR / "settings.json").read_text())
            known = {k: v for k, v in values.items() if k in cls.__dataclass_fields__}
            return cls(**known)
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        path = CONFIG_DIR / "settings.json"
        path.with_suffix(".tmp").write_text(json.dumps(asdict(self), indent=2))
        path.with_suffix(".tmp").replace(path)

    def server_key(self):
        """The settings a running server was started with; others apply at once."""
        return (self.model, self.port, self.context, self.memory_limit and self.memory_gib, self.threads,
                self.headroom_gib, self.prompt_cache, self.api_key, self.vision, self.drive_map)


@dataclass
class Model:
    path: str
    name: str
    size: int
    architecture: str
    experts: int
    chat: bool = True  # its file holds a chat template, or experts, which embedding models lack

    @property
    def title(self):
        """The name as people write it, without the quantization: Gemma 4 26B A4B."""
        words = QUANTIZATION.sub("", self.name).replace("-", " ").replace("_", " ").strip()
        words = re.sub(r"( (it|qat))+$", "", words, flags=re.I)  # instruction-tuned, as every chat model here is
        return words[:1].upper() + words[1:] or self.name

    @property
    def quantization(self):
        found = QUANTIZATION.search(self.name)
        return found[1] if found else ""

    def supported(self, architectures, dense):
        """Whether an inferssd with this support (Installation.support) runs it."""
        # An architecture can have dense models too (Gemma 4 E4B beside 26B-A4B), whose experts are 0.
        return self.architecture in architectures if self.experts else dense and self.chat


def gguf_info(path):
    """(general.architecture, ARCH.expert_count, whether it is a chat model) from a GGUF header.

    Experts settle the last without reading on; a dense model is one when it has a chat template.
    """
    architecture, experts, chat = "", 0, False
    try:
        with open(path, "rb") as f:
            def take(fmt):
                data = f.read(struct.calcsize(fmt))
                return struct.unpack("<" + fmt, data)[0]

            def string():
                return f.read(take("Q")).decode("utf-8", "replace")

            if f.read(4) != b"GGUF":
                return architecture, experts, chat
            take("I"), take("Q")
            scalar = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
            integer = {4: "I", 5: "i", 10: "Q", 11: "q"}
            for _ in range(take("Q")):
                key, kind = string(), take("I")
                if key == "general.architecture" and kind == 8:
                    architecture = string()
                elif key == "tokenizer.chat_template" and kind == 8:
                    chat = True
                    f.seek(take("Q"), 1)
                elif architecture and key == f"{architecture}.expert_count" and kind in integer:
                    experts = take(integer[kind])
                    if experts:
                        return architecture, experts, True
                elif kind in scalar:
                    f.seek(scalar[kind], 1)
                elif kind == 8:
                    f.seek(take("Q"), 1)
                elif kind == 9:
                    element, count = take("I"), take("Q")
                    if element in scalar:
                        f.seek(scalar[element] * count, 1)
                    else:
                        for _ in range(count):
                            f.seek(take("Q"), 1)
                else:
                    break
    except (OSError, struct.error):
        pass
    return architecture, experts, chat


@lru_cache(maxsize=512)
def _gguf_info(path, _size, _changed):
    return gguf_info(path)


class GgufReader:
    """The values of a GGUF header, read in order from an open file."""

    SIZES = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}

    def __init__(self, file):
        self.file = file
        if file.read(4) != b"GGUF":
            raise ValueError("not a GGUF file")
        self.take("I")
        self.tensors, self.pairs = self.take("Q"), self.take("Q")

    def take(self, fmt):
        return struct.unpack("<" + fmt, self.file.read(struct.calcsize(fmt)))[0]

    def string(self):
        return self.file.read(self.take("Q")).decode("utf-8", "replace")

    def skip(self, kind):
        if kind in self.SIZES:
            self.file.seek(self.SIZES[kind], 1)
        elif kind == 8:
            self.file.seek(self.take("Q"), 1)
        elif kind == 9:
            element, count = self.take("I"), self.take("Q")
            if element in self.SIZES:
                self.file.seek(self.SIZES[element] * count, 1)
            else:
                for _ in range(count):
                    self.skip(element)
        else:
            raise ValueError(f"unknown GGUF value type {kind}")


def gguf_tensors(path):
    """[(name, bytes)] of the tensors in one GGUF file, from their offsets."""
    with open(path, "rb") as f:
        header = GgufReader(f)
        alignment = 32
        for _ in range(header.pairs):
            key, kind = header.string(), header.take("I")
            if key == "general.alignment" and kind == 4:
                alignment = header.take("I")
            else:
                header.skip(kind)
        tensors = []
        for _ in range(header.tensors):
            name = header.string()
            f.seek(8 * header.take("I") + 4, 1)  # dimensions, type
            tensors.append((header.take("Q"), name))
        data = -(-f.tell() // alignment) * alignment
    ends = sorted(offset for offset, _ in tensors)[1:] + [os.path.getsize(path) - data]
    sizes = dict(zip(sorted(offset for offset, _ in tensors), ends))
    return [(name, sizes[offset] - offset) for offset, name in tensors]


def gguf_template(path):
    """The chat template in a GGUF file, or "" when it has none or cannot be read."""
    try:
        with open(path, "rb") as f:
            header = GgufReader(f)
            for _ in range(header.pairs):
                key, kind = header.string(), header.take("I")
                if key == "tokenizer.chat_template" and kind == 8:
                    return header.string()
                header.skip(kind)
    except (OSError, ValueError, struct.error):
        pass
    return ""


def tolerant_template(template):
    """TEMPLATE with system messages allowed anywhere, or "" when it needs no change.

    Qwen3.5's template refuses a system message that is not the first one, and Codex sends two, so every
    request of its would fail. The change writes a later one where it stands, as the template writes the first.
    """
    if "<|im_start|>system" not in template:
        return ""
    changed = LATE_SYSTEM.sub(lambda _: r"{{- '<|im_start|>system\n' + content + '<|im_end|>\n' }}", template)
    return changed if changed != template else ""


def gguf_tensor_bytes(path):
    """(routed expert bytes, other tensor bytes) in one GGUF file."""
    experts = other = 0
    for name, size in gguf_tensors(path):
        if "_exps" in name:
            experts += size
        else:
            other += size
    return experts, other


def expert_layers(path):
    """The layers of a model that have routed experts, in order; [] when its files cannot be read."""
    try:
        names = [name for shard in model_shards(path) for name, _ in gguf_tensors(shard)]
    except (OSError, ValueError, struct.error):
        return []
    return sorted({int(name.split(".")[1]) for name in names
                   if name.startswith("blk.") and "_exps" in name and name.split(".")[1].isdigit()})


def model_shards(path):
    """A model's GGUF files: the shards of a split GGUF, or the file itself."""
    path = Path(path)
    if "-00001-of-" in path.name:
        prefix = path.name.split("-00001-of-")[0]
        return sorted(path.parent.glob(glob.escape(prefix) + "-*-of-*.gguf"))
    return [path]


def model_projector(path):
    """The projector beside a model, or beside its quantization's folder in a downloaded repository; or None."""
    folder = Path(path).parent
    for place in (folder, folder.parent) if "--" in folder.parent.name else (folder,):
        if found := best_projector([p for p in place.glob("*.gguf") if "mmproj" in p.name.lower()]):
            return found
    return None


def find_models(folders):
    """Every whole GGUF model under FOLDERS: one entry per model, its first shard, the size of all its shards."""
    models, seen = [], set()
    for folder in folders:
        for path in sorted(Path(folder).expanduser().rglob("*.gguf")):
            name = path.name
            shard = SHARD.search(name)
            real = path.resolve()
            # A folder can lie inside another one on the list.
            if real in seen or is_companion(name) or shard and int(shard[1]) != 1:
                continue
            seen.add(real)
            try:
                shards = [p.stat() for p in model_shards(path)]
                if shard and len(shards) != int(shard[2]):
                    continue  # still downloading, or files are missing
                info = _gguf_info(str(path), shards[0].st_size, shards[0].st_mtime_ns)
            except OSError:
                continue
            name = SHARD.sub("", name).removesuffix(".gguf")
            models.append(Model(str(path), name, sum(s.st_size for s in shards), *info))
    return models


def port_free(port, host="127.0.0.1"):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def lan_address():
    """This machine's address on its local network, as other devices reach it.

    The main routing table's default route gives it (its source, or its device's address). Asking the
    kernel which route a packet would take does not: a VPN or a container bridge can claim that route.
    """
    def run(*argv):
        return subprocess.run(argv, capture_output=True, text=True, timeout=2).stdout.split()

    try:
        words = run("ip", "-4", "route", "show", "default")
        if "src" in words:
            return words[words.index("src") + 1]
        if "dev" in words:
            address = run("ip", "-4", "-o", "addr", "show", "dev", words[words.index("dev") + 1])
            if "inet" in address:
                return address[address.index("inet") + 1].split("/")[0]
    except (OSError, subprocess.SubprocessError):
        pass
    return socket.gethostbyname(socket.gethostname())


class Forwarder:
    """Plain TCP forwarding from 0.0.0.0:PORT to the loopback server, for other devices on the network."""

    def __init__(self, listen_port, target_port):
        self.target = ("127.0.0.1", target_port)
        self.server = socket.create_server(("0.0.0.0", listen_port), reuse_port=False)
        self.server.settimeout(0.5)
        self.stopped = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.stopped.is_set():
            try:
                client, _ = self.server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                upstream = socket.create_connection(self.target, timeout=5)
            except OSError:
                client.close()
                continue
            upstream.settimeout(None)
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    @staticmethod
    def _pump(source, destination):
        try:
            while data := source.recv(65536):
                destination.sendall(data)
        except OSError:
            pass
        finally:
            for s in (source, destination):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def close(self):
        self.stopped.set()
        self.server.close()


class Engine:
    """One inferssd server at a time, started with inferssd's launcher and stopped with Ctrl+C as a person would.

    States: stopped, loading, ready, stopping, failed. on_state(state, detail) and on_log(text) are called
    from worker threads.
    """

    def __init__(self, on_state, on_log):
        self.on_state, self.on_log = on_state, on_log
        self.state = "stopped"
        self.process = None
        self.settings = None  # the settings the current server was started with
        self.model = None
        self.run_dir = None
        self.problem = ""  # why the last load failed
        self.forwarder = None
        self.lock = threading.Lock()
        self.generation = 0
        self.launcher_log = None
        self.context = 0  # tokens the running server keeps; what it reports, once it is ready
        self.images = self.can_think = self.can_skip_thinking = False  # what it reports of the model
        self.reprofile = False  # measure the machine again on the next load

    def _log(self, text):
        """The launcher's output and Studio's own messages: to the window and beside the run's folder."""
        if self.launcher_log:
            try:
                self.launcher_log.write(text)
            except (OSError, ValueError):
                pass
        self.on_log(text)

    def _set(self, state, detail=""):
        self.state = state
        self.on_state(state, detail)

    def start(self, model, settings):
        with self.lock:
            if self.state not in ("stopped", "failed"):
                raise RuntimeError("a model is already loaded")
            installation = find_inferssd(settings.inferssd_dir)
            if not installation:
                raise RuntimeError("inferssd was not found: install it, or choose its folder, on the Engine page")
            if not port_free(settings.port):
                raise RuntimeError(f"port {settings.port} is already in use; choose another on the Server page")
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            memory = settings.memory_gib * 2**30 if settings.memory_limit else (
                os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
            policy = DATA_DIR / "runtime-policy.json"
            policy.write_text(json.dumps({
                "platform": "linux", "lock_path": str(DATA_DIR / "runtime.lock"),
                "stop_path": str(DATA_DIR / "runtime.stop"), "memory_budget_bytes": memory,
                "minimum_memlock_bytes": 0, "cleanup_seconds": 30,
            }))
            runs = DATA_DIR / "runs"
            runs.mkdir(exist_ok=True)
            self.run_dir = runs / time.strftime("%Y%m%d-%H%M%S")
            if self.launcher_log:
                self.launcher_log.close()
            # The launcher creates the run folder itself (it must be new), so this log sits beside it.
            self.launcher_log = open(self.run_dir.with_suffix(".launcher.log"), "a", buffering=1, errors="replace")
            argv = installation.launch_argv() + ["--execute", "--resources", str(installation.resources),
                    "--model", model.path,
                    "--runtime-policy", str(policy), "--port", str(settings.port),
                    "--output-dir", str(self.run_dir)]
            if settings.context:
                argv += ["--context", str(settings.context)]
            if settings.threads > 0:
                argv += ["--threads", str(settings.threads), "--batch-threads", str(settings.threads)]
            if not settings.prompt_cache:
                argv += ["--prompt-cache", "off"]
            projector = model_projector(model.path) if settings.vision else None
            if projector:
                argv += ["--mmproj", str(projector)]
            if self.reprofile:
                argv += ["--reprofile"]
            if not settings.drive_map:
                argv += ["--no-layer-events"]
            headroom = self.headroom_mib(installation, model, settings)
            if headroom:
                argv += ["--set", f"host.headroom_mib={headroom}"]
            if template := tolerant_template(gguf_template(model.path)):
                file = DATA_DIR / "chat-template.jinja"
                file.write_text(template)
                argv += ["--template", str(file)]
            argv += ["--", "--alias", model.name]
            if settings.api_key:
                argv += ["--api-key", settings.api_key]
            self._log(f"$ {' '.join(a if a != settings.api_key else '••••' for a in argv)}\n")
            self.process = subprocess.Popen(argv, cwd=str(installation.root), stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                            start_new_session=True, text=True, errors="replace",
                                            env={**os.environ, "INFERSSD_USAGE_DIR": str(USAGE_DIR)})
            self.reprofile = False
            self.context = settings.context
            self.settings = Settings(**asdict(settings))
            self.model = model
            self.generation += 1
            generation = self.generation
            self._set("loading", model.name)
        threading.Thread(target=self._read_launcher, args=(self.process,), daemon=True).start()
        threading.Thread(target=self._tail_server_log, args=(generation,), daemon=True).start()
        threading.Thread(target=self._wait_ready, args=(self.process, generation), daemon=True).start()

    def headroom_mib(self, installation, model, settings):
        """The memory the expert cache leaves free, in MiB, or 0 for inferssd's own default.

        On a CPU-only engine the model's other weights are read from the file as the system caches it, in
        the same RAM the expert cache takes: unless they keep room, decode reads them from disk again for
        every token. So the automatic headroom is their size and 1 GiB more. A GPU engine holds them in
        VRAM, and the default stands.
        """
        if settings.headroom_gib > 0:
            return settings.headroom_gib * 1024
        if installation.gpu_backends() != []:
            return 0
        try:
            other = sum(gguf_tensor_bytes(shard)[1] for shard in model_shards(model.path))
        except (OSError, ValueError, struct.error) as error:
            self._log(f"Could not size the model's weights ({error}); using inferssd's memory headroom\n")
            return 0
        headroom = -(-other // 2**20) + 1024
        self._log(f"Keeping {headroom / 1024:.1f} GiB free for the model's {other / 2**30:.1f} GiB of "
                  f"non-expert weights (CPU-only engine)\n")
        return headroom

    def _read_launcher(self, process):
        for line in process.stdout:
            # The launcher's receipts are long JSON lines; keep the log readable.
            self._log(line if len(line) < 400 else line[:400] + " …\n")

    def _tail_server_log(self, generation):
        path, offset = None, 0
        while generation == self.generation and self.state in ("loading", "ready", "stopping"):
            path = path or (self.run_dir / "server.log" if (self.run_dir / "server.log").exists() else None)
            if path:
                try:
                    with open(path, errors="replace") as f:
                        f.seek(offset)
                        text = f.read()
                        offset = f.tell()
                    if text:
                        self.on_log(text)
                except OSError:
                    pass
            time.sleep(0.5)

    def _wait_ready(self, process, generation):
        url = f"http://127.0.0.1:{self.settings.port}/health"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while process.poll() is None and generation == self.generation:
            try:
                with opener.open(url, timeout=2) as response:
                    if response.status == 200 and self.state == "loading":
                        if self.settings.lan:
                            self.start_lan()
                        self._read_properties(opener)
                        self._set("ready", self.model.name)
            except OSError:
                pass
            time.sleep(1 if self.state == "loading" else 2)
        code = process.wait()
        # Whichever of this thread and stop() sees the exit first settles the state, once.
        with self.lock:
            if generation != self.generation:
                return
            self.generation += 1
            self.stop_lan()
            if self.state == "stopping":
                self._set("stopped")
            else:
                self.problem = f"the server exited with code {code}; the log on the Server page says why"
                self._set("failed", self.problem)

    def _read_properties(self, opener):
        """Ask the server for the context length it settled on, and for what the model can do."""
        headers = {"Authorization": f"Bearer {self.settings.api_key}"} if self.settings.api_key else {}
        try:
            request = urllib.request.Request(f"http://127.0.0.1:{self.settings.port}/props", headers=headers)
            with opener.open(request, timeout=5) as response:
                properties = json.load(response)
            self.context = int(properties["default_generation_settings"]["n_ctx"]) or self.context
        except (OSError, ValueError, KeyError, TypeError):
            properties = {}
        reasoning = properties.get("reasoning") or {}
        self.can_think = bool(reasoning)
        self.can_skip_thinking = bool(reasoning.get("can_turn_off"))
        self.images = bool((properties.get("modalities") or {}).get("vision"))

    def stop(self):
        """Stop the server and wait for its cleanup; the state is final on return. Blocking: call it from a
        worker thread."""
        with self.lock:
            process, generation = self.process, self.generation
            if not process or process.poll() is not None:
                self.generation += 1
                self._set("stopped")
                return
            self._set("stopping")
        self.stop_lan()
        try:
            os.killpg(process.pid, signal.SIGINT)
            process.wait(timeout=90)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        except ProcessLookupError:
            process.wait()
        with self.lock:
            if generation == self.generation:
                self.generation += 1
                self._set("stopped")

    def start_lan(self):
        self.stop_lan()
        try:
            self.forwarder = Forwarder(self.settings.lan_port, self.settings.port)
            self._log(f"Serving on the local network at http://{lan_address()}:{self.settings.lan_port}/v1\n")
        except OSError as error:
            self._log(f"Local network serving failed on port {self.settings.lan_port}: {error}\n")

    def stop_lan(self):
        if self.forwarder:
            self.forwarder.close()
            self.forwarder = None

    def server_log_path(self):
        if not self.run_dir:
            return None
        for name in ("server.log", "server.log.gz"):
            if (self.run_dir / name).exists():
                return self.run_dir / name
        return None
