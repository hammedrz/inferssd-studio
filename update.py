# SPDX-License-Identifier: MIT
"""Updating inferssd: what there is to update to, and running the update. Nothing here touches GTK.

An installation from inferssd's installer is updated by running that installer again, which builds the new
release beside the old one and switches to it at the end. A source checkout is moved forward along its
branch with git, which refuses to touch files that were edited, and then built where it was built before.
"""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from system import INSTALLER, RELEASES, memory, version_number

NEEDED = {"git": "git", "curl": "curl", "python3": "python3", "cc": "gcc", "c++": "g++"}  # command: Ubuntu's package


@dataclass
class Status:
    """What a check found."""
    installed: str = ""
    released: bool = False  # the installer put it here
    latest: str = ""  # the newest release
    published: str = ""  # its date
    notes: str = ""  # its notes, in Markdown
    page: str = ""
    branch: str = ""  # a checkout's branch, and the one it follows
    upstream: str = ""
    commits: list = field(default_factory=list)  # (hash, subject) the checkout lacks, newest first
    ahead: int = 0  # commits of its own
    edited: list = field(default_factory=list)  # files with local edits
    unbuilt: bool = False  # the source is not the one the engine was built from

    def release_newer(self):
        ours, theirs = version_number(self.installed), version_number(self.latest)
        return bool(theirs and (not ours or theirs > ours))

    def available(self):
        return self.release_newer() if self.released or not self.installed else bool(self.commits) or self.unbuilt


def newest_release():
    """GitHub's record of inferssd's latest release."""
    request = urllib.request.Request(RELEASES, headers={"User-Agent": "inferssd-studio",
                                                        "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def git(root, *arguments, timeout=120):
    result = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True, timeout=timeout,
                            stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        raise RuntimeError(lines[-1] if lines else f"git {arguments[0]} failed")
    return result.stdout.strip("\n")


def is_checkout(root):
    return (Path(root) / ".git").exists()


def check(installation):
    """Ask GitHub, and a checkout's own remote, what is new. Raises OSError or RuntimeError."""
    status = Status(installed=installation.version() if installation else "",
                    released=bool(installation and installation.released()))
    release = newest_release()
    status.latest, status.published = release["tag_name"], (release.get("published_at") or "")[:10]
    status.notes, status.page = release.get("body") or "", release.get("html_url") or ""
    if installation and not status.released and is_checkout(installation.root):
        root = installation.root
        status.branch = git(root, "branch", "--show-current")
        status.unbuilt = installation.revision() not in ("", "unknown", git(root, "rev-parse", "HEAD"))
        try:
            status.upstream = git(root, "rev-parse", "--abbrev-ref", "@{upstream}")
        except RuntimeError:
            return status  # it follows no branch
        git(root, "fetch", "--quiet", timeout=600)
        log = git(root, "log", "--format=%h%x09%s", "-n", "300", "HEAD..@{upstream}")
        status.commits = [tuple(line.split("\t", 1)) for line in log.splitlines() if "\t" in line]
        status.ahead = int(git(root, "rev-list", "--count", "@{upstream}..HEAD"))
        # -z, since git quotes unusual names otherwise.
        status.edited = [e[3:] for e in git(root, "status", "--porcelain", "-z", "-uno").split("\0") if e[3:]]
    return status


def missing_tools():
    """The packages, by Ubuntu's names, that a build still needs."""
    return [package for command, package in NEEDED.items() if not shutil.which(command)]


def jobs():
    """Compilers to run at once: one a processor, as far as 2 GiB of memory each allows."""
    return max(1, min(os.cpu_count() or 4, int(memory()[1] / 2**31)))


def release_script(home):
    """The commands that install the latest release into HOME."""
    return "\n".join(["set -eu", f"export INFERSSD_HOME={shlex.quote(str(home))} INFERSSD_JOBS={jobs()}",
                      "script=$(mktemp)", 'trap \'rm -f "$script"\' EXIT', 'echo "Downloading the installer"',
                      # Whole before it runs: a download cut short must not run in part.
                      f'curl -fsSL --retry 3 -o "$script" {INSTALLER}', 'sh "$script"'])


def checkout_script(installation):
    """The commands that move a source checkout forward and build it again; ValueError when it has no build."""
    root = Path(installation.root).resolve()
    try:
        binary = Path(json.loads(installation.resources.read_text())["binary"])
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("engine-resources.json does not say where the engine was built") from None
    build = binary.parent.parent
    if not (build / "CMakeCache.txt").is_file():
        raise ValueError(f"{build} is not a CMake build folder")
    python = installation.python
    backends = installation.gpu_backends() or []
    memprobe = " inferssd-memprobe" if {"CUDA", "HIP", "ROCm"} & set(backends) else ""
    q = shlex.quote
    return "\n".join([
        "set -eu", f"cd {q(str(root))}", f"PATH={q(str(python.parent))}:\"$PATH\"; export PATH",
        'echo "Updating the source"', "git merge --ff-only '@{upstream}'",
        'echo "Building the engine"',
        f"cmake --build {q(str(build))} --parallel {jobs()} "
        "--target inferssd-server inferssd-cpuprobe inferssd-ssdprobe" + memprobe,
        'echo "Installing the framework"', f"{q(str(python))} -m pip install --quiet './framework[hf]'",
        "script=scripts/dev/engine-resources.py", '[ -f "$script" ] || script=scripts/engine-resources.py',
        # Written beside and moved into place, so that the engine in use always has a whole description.
        f'{q(str(python))} "$script" --build {q(str(build))} --output engine-resources.json.new',
        "mv engine-resources.json.new engine-resources.json", 'echo "Done"'])


class Update:
    """One running update. ON_TEXT gets its output and ON_DONE its exit code, both on a worker thread."""

    STEP = re.compile(r"^\[(\d+)/(\d+)\]|^\[ *(\d+)%\]")  # ninja's and make's progress

    def __init__(self, script, on_text, on_done):
        self.on_text, self.on_done = on_text, on_done
        self.step, self.fraction = "Starting", None
        self.cancelled = False
        self.process = subprocess.Popen(["sh", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, text=True, errors="replace", bufsize=1,
                                        start_new_session=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        threading.Thread(target=self._read, daemon=True).start()

    STEPS = ("Downloading the installer", "Updating the source", "Building the engine", "Installing the framework",
             "Cloning into", "Building InferSSD", "Successfully installed", "Installed:")
    NAMES = {"Cloning into": "Downloading the source", "Building InferSSD": "Setting up the build",
             "Successfully installed": "Building the engine", "Installed:": "Finishing"}

    def _read(self):
        with self.process.stdout as output:
            for line in output:
                if found := self.STEP.match(line):
                    self.fraction = int(found[1]) / int(found[2]) if found[1] else int(found[3]) / 100
                    self.step = "Building the engine"
                elif start := next((s for s in self.STEPS if line.startswith(s)), None):
                    self.step, self.fraction = self.NAMES.get(start, start), None
                self.on_text(line)
        self.on_done(self.process.wait())

    def cancel(self):
        """Ask the whole group to end: the installer then removes what it had begun."""
        self.cancelled = True
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
