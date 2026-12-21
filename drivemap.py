# SPDX-License-Identifier: MIT
"""Which experts a running model uses, and whether each came from memory or from the SSD.

inferssd writes an event for each layer it runs to native-events.jsonl in the run folder: the experts the
layer chose, and which of them its cache in memory held. This reads those events as they arrive. The engine
does not say when it drops an expert from the cache, so a cell tells how the expert was last served, not
where it is now. Nothing here touches GTK.
"""

import json
import time
from collections import deque
from pathlib import Path

UNUSED, MEMORY, SSD = 0, 1, 2  # how an expert was last served
CHUNK = 4 * 2**20  # bytes of events read at once
WINDOW = 3  # seconds the live figures look back


class DriveMap:
    def __init__(self):
        self.reset()

    def reset(self, path=None, layers=(), experts=0):
        """Follow the events in PATH, of a model with routed experts in LAYERS, EXPERTS in each."""
        self.path = Path(path) if path else None
        self.offset, self.rest = 0, b""
        self.layers, self.experts = list(layers), experts
        self.rows = {layer: i for i, layer in enumerate(self.layers)}
        size = len(self.layers) * experts
        self.state = bytearray(size)
        self.used = [0.0] * size  # when, by the monotonic clock
        self.uses = [0] * size
        self.version = 0  # changes with the map
        self.hits = self.misses = 0
        self.read = 0  # bytes of experts from the SSD
        self.seen = 0  # experts used at least once
        self.recent = deque()  # (time, experts from memory, experts from the SSD, bytes read)
        self.steps = deque()  # when each decode step's last layer ran

    def update(self, now=None):
        """Read the events added since the last call; True when there were any."""
        now = time.monotonic() if now is None else now
        for old in (self.recent, self.steps):
            while old and (old[0][0] if old is self.recent else old[0]) < now - WINDOW:
                old.popleft()
        if not self.path or not self.experts:
            return False
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(CHUNK)
        except OSError:
            return False
        if not data:
            return False
        self.offset += len(data)
        lines = (self.rest + data).split(b"\n")
        self.rest = lines.pop()  # a line still being written
        found = False
        for line in lines:
            if b'"ssd.place.layer"' in line[:60]:
                try:
                    found |= self._layer(json.loads(line), now)
                except (ValueError, KeyError, TypeError, IndexError):
                    continue
        self.version += found
        return found

    def _layer(self, event, now):
        row = self.rows.get(event["layer"])
        if row is None or not event.get("success"):
            return False
        hits = misses = 0
        for expert, cached, vram in zip(event["selected_experts"], event["cache_hit"], event["vram_hit"]):
            if not 0 <= expert < self.experts:
                continue
            cell = row * self.experts + expert
            held = cached or vram
            self.seen += self.state[cell] == UNUSED
            self.state[cell] = MEMORY if held else SSD
            self.used[cell] = now
            self.uses[cell] += 1
            hits, misses = hits + bool(held), misses + (not held)
        read = event.get("read_bytes") or 0
        self.hits, self.misses, self.read = self.hits + hits, self.misses + misses, self.read + read
        self.recent.append((now, hits, misses, read))
        if event.get("decode") and row == len(self.layers) - 1:
            self.steps.append(now)
        return True

    def from_memory(self, live=False):
        """The share of the experts used that memory held, or None; LIVE: in the last seconds."""
        hits, misses = (sum(r[1] for r in self.recent), sum(r[2] for r in self.recent)) if live else (
            self.hits, self.misses)
        return hits / (hits + misses) if hits + misses else None

    def reading(self):
        """Whether experts came from the SSD in the last seconds."""
        return any(r[2] for r in self.recent)

    def speed(self):
        """Decode steps a second in the last seconds, or None when the model is idle."""
        # Steps read at once share a time, so a short span says nothing of their pace.
        if len(self.steps) < 3 or self.steps[-1] - self.steps[0] < WINDOW / 3:
            return None
        return (len(self.steps) - 1) / (self.steps[-1] - self.steps[0])
