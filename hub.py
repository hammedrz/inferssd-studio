# SPDX-License-Identifier: MIT
"""The model catalogue, and resumable downloads from Hugging Face.

Nothing here touches GTK. Files are saved as inferssd's own `-hf` saves them, FOLDER/OWNER--NAME/PATH, so a
model downloaded by either is found by both. Each file is written to PATH.part, checked against the SHA-256
the Hub lists for it, and then renamed, so a file with its final name is always whole.
"""

import hashlib
import http.client
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

HUB = "https://huggingface.co"
REPOSITORY = re.compile(r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*", re.ASCII)
SHARD = re.compile(r"-(\d{5})-of-(\d{5})(?=\.gguf$)")
QUANTIZATION = re.compile(r"(?:^|[-._/])((?:UD-|mixed-)?(?:IQ\d\w*|Q\d\w*|BF16|F16|F32|MXFP4\w*))(?=[-.]|$)", re.I)
SPARE_BYTES = 2**30  # left free on the drive beside a download
CHUNK = 2**20
RETRY_SECONDS = (3, 5, 10, 20, 30)


class HubError(Exception):
    """A failure to show as it is; trying again at once would not help."""


@dataclass(frozen=True)
class CatalogueModel:
    repo: str
    name: str
    maker: str
    size: str  # parameters, total and active
    architecture: str
    suggested: str  # the quantization to offer first: the one inferssd's authors tested, where they name one
    memory_gb: float  # the weights a token reads whole, which should stay in memory
    about: str
    dense: bool = False


# Sizes in memory are inferssd's own facts of each suggested file (app/catalog.py: dense less looked-up weights),
# or measured from the file for the models inferssd does not list.
CATALOGUE = (
    CatalogueModel("google/gemma-4-E4B-it-qat-q4_0-gguf", "Gemma 4 E4B", "Google", "7.5B", "gemma4", "Q4_0", 2.8,
                   "Small enough to run from memory, with nothing streamed from the SSD.", dense=True),
    CatalogueModel("unsloth/gemma-4-26B-A4B-it-GGUF", "Gemma 4 26B A4B", "Google", "26B, 4B active", "gemma4",
                   "UD-Q4_K_XL", 2.6, "Mixture of experts; most of it stays on the SSD."),
    CatalogueModel("unsloth/Qwen3.6-35B-A3B-GGUF", "Qwen3.6 35B A3B", "Alibaba", "35B, 3B active", "qwen35moe",
                   "UD-Q4_K_XL", 2.1, "Mixture of experts; inferssd's tested mid-size model."),
    CatalogueModel("unsloth/Qwen4-35B-A3B-GGUF", "Qwen4 35B A3B", "Alibaba", "35B, 3B active", "qwen4exp",
                   "UD-Q4_K_M", 2.6, "Follows Qwen3.6, with a 20B n-gram table beside its experts."),
    CatalogueModel("mradermacher/DeepSeek-V2-Lite-Chat-GGUF", "DeepSeek V2 Lite", "DeepSeek", "16B, 2.4B active",
                   "deepseek2", "Q8_0", 1.4, "A small mixture-of-experts chat model from 2024."),
    CatalogueModel("unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF", "NemoChonk Nano", "Mistral AI",
                   "95B, 7B active", "nemochonk", "UD-Q8_K_XL", 10.1,
                   "A preview release. It keeps more in memory than its size suggests."),
    CatalogueModel("bartowski/Qwen3.8-Flash-Next-GGUF", "Qwen3.8 Flash Next", "Alibaba", "177B, 3B active",
                   "qwen4exp", "IQ4_XS", 3.1, "Large, yet each token needs only a few GB of it."),
    CatalogueModel("mrfakename/DeepSeek-V4.1-Flash-1017-GGUF", "DeepSeek V4.1 Flash", "DeepSeek",
                   "763B, 8–16B active", "deepseek41", "Q8_0", 8.9, "Very large. The Q8_0 file keeps the official precision."),
    CatalogueModel("unsloth/Muse-Spark-Open-816B-A42B-GGUF", "Muse Spark Open", "Meta", "816B, 42B active",
                   "muse-spark", "UD-Q4_K_XL", 21.1, "The largest here, and the slowest without a strong GPU."),
)


@dataclass(frozen=True)
class RemoteFile:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Variant:
    """One quantization of a repository's model: a GGUF file, or all the shards of one."""
    label: str
    files: tuple

    @property
    def size(self):
        return sum(f.size for f in self.files)


@dataclass(frozen=True)
class Repository:
    repo: str
    commit: str
    architecture: str
    variants: tuple
    projectors: tuple  # RemoteFile: what an image or audio input needs beside the model


def parse_repository(text):
    """owner/name from what a person pastes: the name itself, or a huggingface.co address."""
    text = text.strip()
    text = re.sub(r"^(https?://)?(www\.)?(huggingface\.co|hf\.co)/", "", text)
    repo = "/".join(text.split("?")[0].split("#")[0].strip("/").split("/")[:2]).split(":")[0]
    if not REPOSITORY.fullmatch(repo) or ".." in repo or "--" in repo:
        raise HubError("Enter a repository as owner/name, or paste its huggingface.co address")
    return repo


def is_companion(path):
    """Whether a GGUF goes with a model (a projector, a draft head) rather than being one."""
    name = path.rsplit("/", 1)[-1].lower()
    return "mmproj" in name or name.startswith(("mtp-", "dflash", "imatrix"))


def safe_path(path):
    parts = path.split("/")
    return not any(p in ("", ".", "..") for p in parts) and not re.search(r"[\\:\x00-\x1f]", path)


def variants_of(files):
    """Group a repository's model files into quantizations, smallest first; incomplete shard sets are left out."""
    groups = {}
    for f in files:
        shard = SHARD.search(f.path)
        groups.setdefault((SHARD.sub("", f.path), int(shard[2]) if shard else 1), []).append(f)
    variants = []
    for (path, count), members in groups.items():
        if len(members) != count:
            continue
        stem = path.rsplit("/", 1)[-1].removesuffix(".gguf")
        found = QUANTIZATION.findall(stem)
        variants.append(Variant(found[-1] if found else stem, tuple(sorted(members, key=lambda f: f.path))))
    return tuple(sorted(variants, key=lambda v: v.size))


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follows the Hub's redirect to its file servers without handing them the access token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.remove_header("Authorization")
        return new


_opener = urllib.request.build_opener(_Redirects)


def _open(url, token="", headers=None, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": "inferssd-studio", **(headers or {})})
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    return _opener.open(request, timeout=timeout)


def _refusal(error, repo):
    """What an HTTP error from the Hub means here; None for one worth trying again."""
    if error.code in (401, 403):
        return HubError(f"Hugging Face refused access to {repo}. If the model asks you to accept its terms, do so on "
                        "its page, then save an access token in Preferences")
    if error.code == 404:
        return HubError(f"{repo} was not found on Hugging Face")
    if 400 <= error.code < 500 and error.code not in (408, 416, 429):
        return HubError(f"Hugging Face answered with error {error.code}")
    return None


def fetch_repository(repo, token=""):
    """The GGUF models in REPO at its latest commit, with every file's size and SHA-256."""
    try:
        with _open(f"{HUB}/api/models/{repo}?blobs=true", token) as response:
            data = json.load(response)
    except urllib.error.HTTPError as error:
        raise _refusal(error, repo) or HubError(f"Hugging Face is busy (error {error.code}); try again") from error
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise HubError("Could not reach Hugging Face; check your connection") from error
    models, projectors = [], []
    for item in data.get("siblings") or []:
        path, size = item.get("rfilename", ""), item.get("size")
        sha = (item.get("lfs") or {}).get("sha256")
        if not path.endswith(".gguf") or not size or not sha or not safe_path(path):
            continue
        if not is_companion(path):
            models.append(RemoteFile(path, size, sha))
        elif "mmproj" in path.rsplit("/", 1)[-1].lower():
            projectors.append(RemoteFile(path, size, sha))
    if not models:
        raise HubError(f"{repo} has no GGUF model files")
    return Repository(repo, data["sha"], (data.get("gguf") or {}).get("architecture", ""),
                      variants_of(models), tuple(projectors))


def best_projector(names):
    """The projector to use of several precisions: F16, which every backend runs, else the first."""
    def rank(name):
        base = str(name).rsplit("/", 1)[-1].lower()
        return (0 if "bf16" not in base and "f16" in base else 1 if "bf16" in base else 2, base)
    return min(names, key=rank, default=None)


@dataclass
class Download:
    """One model's files on their way to FOLDER. States: queued, downloading, paused, failed, done."""
    repo: str
    commit: str
    label: str
    name: str
    folder: str  # the repository's folder, FOLDER/OWNER--NAME
    files: list  # of RemoteFile
    state: str = "queued"
    error: str = ""
    note: str = ""  # what it is doing besides downloading
    speed: float = 0.0  # bytes a second, over the last few seconds
    stop: threading.Event = field(default_factory=threading.Event, repr=False)
    thread: threading.Thread = field(default=None, repr=False)

    @property
    def key(self):
        return self.repo, self.files[0].path

    @property
    def size(self):
        return sum(f.size for f in self.files)

    def on_disk(self):
        """Bytes already saved, whole files and partial ones."""
        total = 0
        for f in self.files:
            for path in (Path(self.folder) / f.path, Path(self.folder) / (f.path + ".part")):
                try:
                    total += min(path.stat().st_size, f.size)
                    break
                except OSError:
                    pass
        return total

    def first_file(self):
        return Path(self.folder) / self.files[0].path


class Downloads:
    """The download list: one at a time, the rest queued, kept across restarts.

    on_change() is called from worker threads whenever a download's state or progress changed, and
    on_done(download) when one finished.
    """

    def __init__(self, store, on_change, on_done, token=lambda: ""):
        self.store, self.on_change, self.on_done, self.token = Path(store), on_change, on_done, token
        self.lock = threading.RLock()
        self.items = []
        self._load()

    # ---- the list on disk

    def _load(self):
        try:
            saved = json.loads(self.store.read_text())
            for d in saved:
                files = [RemoteFile(**f) for f in d.pop("files")]
                if files and all(safe_path(f.path) for f in files):
                    self.items.append(Download(files=files, state="paused", **d))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass

    def _save(self):
        keep = [{"repo": d.repo, "commit": d.commit, "label": d.label, "name": d.name, "folder": d.folder,
                 "files": [asdict(f) for f in d.files]} for d in self.items if d.state != "done"]
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.store.with_suffix(".tmp")
            temporary.write_text(json.dumps(keep, indent=1))
            temporary.replace(self.store)
        except OSError:
            pass  # the download itself reports a full drive

    # ---- what the window asks for

    def active(self):
        with self.lock:
            return any(d.state in ("downloading", "queued") for d in self.items)

    def find(self, repo, path):
        with self.lock:
            return next((d for d in self.items if d.key == (repo, path) and d.state != "done"), None)

    def add(self, repository, variant, name, folder, projector=None):
        """Queue VARIANT of REPOSITORY, or resume it when it is on the list already."""
        with self.lock:
            existing = self.find(repository.repo, variant.files[0].path)
            if existing:
                self.resume(existing)
                return existing
            target = Path(folder) / repository.repo.replace("/", "--")
            files = list(variant.files) + ([projector] if projector else [])
            download = Download(repository.repo, repository.commit, variant.label, name, str(target), files)
            self._check_space(download)
            self.items.append(download)
            self._save()
        self._next()
        return download

    def _check_space(self, download):
        folder = Path(download.folder)
        while not folder.exists():
            folder = folder.parent
        need = download.size - download.on_disk() + SPARE_BYTES
        free = shutil.disk_usage(folder).free
        if need > free:
            raise HubError(f"Not enough space: this needs {need / 1e9:.1f} GB and the drive has {free / 1e9:.1f} GB "
                           "free. Choose another download folder in Preferences")

    def pause(self, download):
        with self.lock:
            if download.state in ("downloading", "queued"):
                download.state, download.note, download.speed = "paused", "", 0.0
                download.stop.set()
        self.on_change()
        self._next()

    def resume(self, download):
        with self.lock:
            if download.state in ("paused", "failed"):
                self._check_space(download)
                download.state, download.error = "queued", ""
        self.on_change()
        self._next()

    def cancel(self, download):
        """Take DOWNLOAD off the list and delete its unfinished files; files already whole stay."""
        self.pause(download)

        def remove():
            if download.thread:
                download.thread.join()
            for f in download.files:
                (Path(download.folder) / (f.path + ".part")).unlink(missing_ok=True)
            with self.lock:
                if download in self.items:
                    self.items.remove(download)
                self._save()
            self.on_change()

        threading.Thread(target=remove, daemon=True).start()

    def dismiss(self, download):
        with self.lock:
            if download in self.items and download.state == "done":
                self.items.remove(download)
        self.on_change()

    def stop_all(self):
        """Pause everything, for the window closing. The list on disk resumes it next time."""
        with self.lock:
            threads = [d.thread for d in self.items if d.thread]
            for d in self.items:
                if d.state in ("downloading", "queued"):
                    d.state = "paused"
                    d.stop.set()
        for thread in threads:
            thread.join(timeout=1)

    # ---- the work

    def _next(self):
        with self.lock:
            if any(d.state == "downloading" for d in self.items):
                return
            download = next((d for d in self.items if d.state == "queued"), None)
            if not download:
                return
            previous = download.thread
            download.state, download.stop = "downloading", threading.Event()
            download.thread = threading.Thread(target=self._run, args=(download, download.stop, previous), daemon=True)
            download.thread.start()
        self.on_change()

    def _run(self, download, stop, previous):
        if previous:
            previous.join()  # a paused transfer may still be closing its file
        error = ""
        try:
            for f in download.files:
                self._fetch(download, f, stop)
                if stop.is_set():
                    return
        except HubError as problem:
            error = str(problem)
        except OSError as problem:
            error = f"Could not write the file: {problem.strerror or problem}"
        except Exception as problem:  # noqa: BLE001 - or the list would show it downloading for ever
            error = f"The download stopped: {problem}"
        with self.lock:
            if stop.is_set():
                return
            download.speed, download.note = 0.0, ""
            download.state, download.error = ("failed", error) if error else ("done", "")
            self._save()
        self.on_change()
        if not error:
            self.on_done(download)
        self._next()

    def _fetch(self, download, f, stop):
        """Bring one file to its final name, continuing its .part file, until it is whole or STOP is set."""
        target = Path(download.folder) / f.path
        if target.is_file() and target.stat().st_size == f.size:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        digest = hashlib.sha256()
        have = 0
        with open(part, "ab+") as out:
            out.seek(0)
            if out.seek(0, os.SEEK_END) > f.size:
                out.truncate(0)
            out.seek(0)
            # Bytes from an earlier session are read back, so that the hash covers the whole file.
            while chunk := out.read(8 * CHUNK):
                if stop.is_set():
                    return
                digest.update(chunk)
                have += len(chunk)
                download.note = "Checking the part already downloaded"
                self.on_change()
            download.note = ""
            url = f"{HUB}/{download.repo}/resolve/{download.commit}/{urllib.parse.quote(f.path)}"
            attempt = 0
            samples = [(time.monotonic(), have)]
            while have < f.size and not stop.is_set():
                try:
                    with _open(url, self.token(), {"Range": f"bytes={have}-"} if have else None) as response:
                        if have and response.status != 206:
                            out.truncate(0)  # the server sent the file from its start
                            digest, have = hashlib.sha256(), 0
                        while have < f.size and not stop.is_set():
                            chunk = response.read(min(CHUNK, f.size - have))
                            if not chunk:
                                raise http.client.IncompleteRead(b"")
                            self._write(out, chunk)
                            digest.update(chunk)
                            have += len(chunk)
                            attempt, download.note = 0, ""
                            now = time.monotonic()
                            if now - samples[-1][0] >= 0.5:
                                samples = [s for s in samples if now - s[0] < 6][-12:] + [(now, have)]
                                if len(samples) > 1:
                                    download.speed = (have - samples[0][1]) / (now - samples[0][0])
                                self.on_change()
                except urllib.error.HTTPError as error:
                    if refusal := _refusal(error, download.repo):
                        raise refusal from error
                    self._wait(download, stop, attempt)
                    attempt += 1
                except (OSError, http.client.HTTPException):
                    self._wait(download, stop, attempt)
                    attempt += 1
                if attempt:
                    samples = [(time.monotonic(), have)]
            if stop.is_set():
                return
            out.flush()
            os.fsync(out.fileno())
        if digest.hexdigest() != f.sha256:
            part.unlink(missing_ok=True)
            raise HubError(f"{target.name} arrived damaged and was deleted; try again to download it afresh")
        os.replace(part, target)

    @staticmethod
    def _write(out, chunk):
        """Write CHUNK; a full drive or a lost one ends the download rather than counting as a lost connection."""
        try:
            out.write(chunk)
        except OSError as error:
            raise HubError(f"Could not write to the download folder: {error.strerror or error}") from error

    def _wait(self, download, stop, attempt):
        download.speed = 0.0
        download.note = "Connection lost; trying again"
        self.on_change()
        stop.wait(RETRY_SECONDS[min(attempt, len(RETRY_SECONDS) - 1)])
