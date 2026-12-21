# SPDX-License-Identifier: MIT
"""What the machine and the server are doing: load, memory, SSD reads, token use, versions, speed estimates.

Nothing here touches GTK.
"""

import datetime
import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

RELEASES = "https://api.github.com/repos/wici-ai/inferssd/releases/latest"
INSTALLER = "https://github.com/wici-ai/inferssd/releases/latest/download/install.sh"
MACHINE_PROFILE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "inferssd/machine.json"


def memory():
    """(used, total) bytes of RAM, counting the page cache as free."""
    values = {}
    with open("/proc/meminfo") as f:
        for line in f:
            name, _, rest = line.partition(":")
            values[name] = int(rest.split()[0]) * 1024
    return values["MemTotal"] - values["MemAvailable"], values["MemTotal"]


def device_stat(path):
    """The kernel's I/O counters file for the drive that holds PATH, or None when it cannot be told."""
    try:
        number = os.stat(path).st_dev
    except OSError:
        return None
    stat = Path(f"/sys/dev/block/{os.major(number)}:{os.minor(number)}/stat")
    return stat if stat.exists() else None


class Monitor:
    """Processor load and drive reads since the last sample."""

    def __init__(self):
        self.cpu = self._cpu()
        self.reads = None  # (stat file, bytes read, time)

    @staticmethod
    def _cpu():
        with open("/proc/stat") as f:
            ticks = [int(v) for v in f.readline().split()[1:9]]
        return sum(ticks), ticks[3] + ticks[4]

    def processor(self):
        """The processor's load since the last call, 0 to 1."""
        total, idle = self._cpu()
        spent, waited = total - self.cpu[0], idle - self.cpu[1]
        self.cpu = total, idle
        return max(0.0, 1 - waited / spent) if spent > 0 else 0.0

    def drive(self, path):
        """Bytes a second read from the drive that holds PATH since the last call, or None."""
        stat = device_stat(path) if path else None
        if not stat:
            self.reads = None
            return None
        now, read = time.monotonic(), int(stat.read_text().split()[2]) * 512
        before, self.reads = self.reads, (stat, read, now)
        if not before or before[0] != stat or now <= before[2]:
            return None
        return (read - before[1]) / (now - before[2])


# ---------------------------------------------------------------- token use


@dataclass
class Usage:
    requests: int = 0
    read: int = 0  # prompt tokens
    cached: int = 0  # of those, the ones the server already held
    written: int = 0

    def add(self, event):
        self.requests += 1
        self.read += event.get("input_tokens") or 0
        self.cached += event.get("cached_tokens") or 0
        self.written += event.get("output_tokens") or 0


def client_name(event):
    """Who sent a request, from the key it came with, its User-Agent and its route."""
    client = event.get("client") or ""
    agent = (event.get("user_agent") or "").lower()
    for mark, name in (("claude", "Claude Code"), ("codex", "Codex"), ("opencode", "OpenCode"), ("qwen", "Qwen Code"),
                       ("inferssd-studio", "Chat")):
        if mark in client.lower() or mark in agent:
            return name
    if "applewebkit" in agent:
        return "Chat"
    if client.startswith("inferssd-"):
        return client.removeprefix("inferssd-")
    return "Other apps"


class UsageLog:
    """Reads inferssd's usage events (docs/reference/usage-events.md) as the server appends them."""

    def __init__(self, folder):
        self.path = Path(folder) / "usage-events.jsonl"
        self.offset = 0
        self.open = {}  # request_id: its request_received event
        self.days = {}  # (local date, client): Usage
        self.speed = None  # tokens a second of the last answer

    def update(self):
        """Read what was added since the last call; True when that changed the figures."""
        try:
            size = self.path.stat().st_size
            if size < self.offset:
                self.__init__(self.path.parent)
            if size == self.offset:
                return False
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return False
        end = data.rfind(b"\n") + 1  # a line still being written waits for the next call
        self.offset += end
        for line in data[:end].splitlines():
            try:
                self._event(json.loads(line))
            except (ValueError, TypeError, AttributeError):
                continue
        return end > 0

    def _event(self, event):
        if event.get("type") == "request_received":
            self.open[event.get("request_id")] = event
        elif event.get("type") == "usage_finalized":
            client = client_name(self.open.pop(event.get("request_id"), {}))
            when = datetime.datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00")).astimezone()
            self.days.setdefault((when.date(), client), Usage()).add(event)
            written, spent = event.get("output_tokens") or 0, event.get("output_ms") or 0
            if written >= 5 and spent:
                self.speed = written * 1000 / spent

    def total(self, days):
        """{client: Usage} over the last DAYS days, today included."""
        since = datetime.date.today() - datetime.timedelta(days=days - 1)
        clients = {}
        for (date, client), usage in self.days.items():
            if date >= since:
                sum_ = clients.setdefault(client, Usage())
                for name in ("requests", "read", "cached", "written"):
                    setattr(sum_, name, getattr(sum_, name) + getattr(usage, name))
        return clients


# ---------------------------------------------------------------- versions


def version_number(text):
    """A release number such as 261218.696 as a tuple that compares, or None."""
    try:
        return tuple(int(part) for part in str(text).split("."))
    except ValueError:
        return None


# ---------------------------------------------------------------- speed estimates


def _profile(installation, arguments, timeout):
    argv = [str(installation.launcher), "profile", "--resources", str(installation.resources), "--json", *arguments]
    result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        raise RuntimeError(lines[-1] if lines else "inferssd profile failed")
    return json.loads(result.stdout)


def speed_estimates(installation, drive, measure=False):
    """{(repository, quantization): tokens a second} that inferssd expects of its catalogue on this machine.

    DRIVE is a model file on the drive to read from. Measuring the machine keeps it busy for a minute or
    more, so without MEASURE this only uses a profile that exists.
    """
    if not measure and not MACHINE_PROFILE.exists():
        return {}
    data = _profile(installation, ["--model", str(drive)] + (["--reprofile"] if measure else []), 900)
    return {(e["model"], e["quantization"].lower()): e["decode_tokens_per_second"]
            for e in data.get("estimates", []) if e.get("decode_tokens_per_second")}


def machine():
    """inferssd's measurements of this machine; empty before the first one."""
    try:
        data = json.loads(MACHINE_PROFILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def drives(data):
    """[(drive name, its best random read speed in bytes a second)] from the machine profile."""
    return [(drive.get("model") or "Drive", max(point.get("Bps", 0) for point in drive["random_read"]))
            for drive in data.get("storage") or [] if drive.get("random_read")]
