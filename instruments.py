# SPDX-License-Identifier: MIT
"""The drawn widgets: meters, the speed trace, sizes to scale, and the drive map."""

import math
import time
from collections import deque

from gi.repository import Adw, Gdk, GLib, Graphene, Gsk, Gtk, Pango

from drivemap import SSD, UNUSED
from style import color, mix, rgba


def label(text="", style="", **properties):
    widget = Gtk.Label(label=text, **{"xalign": 0, **properties})
    for name in style.split():
        widget.add_css_class(name)
    return widget


def rounded(snapshot, x, y, width, height, radius, fill):
    shape = Gsk.RoundedRect()
    shape.init_from_rect(Graphene.Rect().init(x, y, width, height), radius)
    snapshot.push_rounded_clip(shape)
    snapshot.append_color(fill, Graphene.Rect().init(x, y, width, height))
    snapshot.pop()


class Meter(Gtk.Widget):
    """A row of segments, lit up to a fraction."""

    def __init__(self, segments=24):
        super().__init__(hexpand=True, height_request=9, accessible_role=Gtk.AccessibleRole.METER)
        self.segments, self.fraction, self.hot = segments, 0.0, False

    def set(self, fraction, hot=False):
        fraction = max(0.0, min(1.0, fraction or 0.0))
        lit = math.ceil(fraction * self.segments - 0.2)
        if (lit, hot) != (math.ceil(self.fraction * self.segments - 0.2), self.hot):
            self.queue_draw()
        self.fraction, self.hot = fraction, hot
        self.update_property([Gtk.AccessibleProperty.VALUE_NOW], [fraction])

    def do_snapshot(self, snapshot):
        width, height, gap = self.get_width(), self.get_height(), 2.5
        each = (width - gap * (self.segments - 1)) / self.segments
        lit = math.ceil(self.fraction * self.segments - 0.2)
        on, off = rgba("hot" if self.hot else "ink"), rgba("ink", 0.12)
        for i in range(self.segments):
            rounded(snapshot, i * (each + gap), 0, each, height, 2, on if i < lit else off)


class Trace(Gtk.Widget):
    """The last minute of the speed, as bars."""

    def __init__(self, length=60):
        super().__init__(hexpand=True, height_request=30)
        self.values = deque([0.0] * length, length)

    def add(self, value):
        if value or any(self.values):
            self.values.append(value or 0.0)
            self.queue_draw()

    def do_snapshot(self, snapshot):
        width, height, peak = self.get_width(), self.get_height(), max(max(self.values), 1.0)
        each = width / len(self.values)
        on, off = rgba("ink", 0.75), rgba("ink", 0.12)
        for i, value in enumerate(self.values):
            tall = max(2.0, value / peak * height)
            rounded(snapshot, i * each, height - tall, max(1.0, each - 1.5), tall, 1, on if value else off)


class Thumbnail(Gtk.Widget):
    """A picture no larger than SIDE either way. Gtk.Picture would take its whole natural size."""

    def __init__(self, texture, side):
        fit = min(1, side / max(texture.get_width(), texture.get_height()))
        self.texture = texture
        self.size = max(1, int(texture.get_width() * fit)), max(1, int(texture.get_height() * fit))
        super().__init__(halign=Gtk.Align.START, valign=Gtk.Align.START, accessible_role=Gtk.AccessibleRole.IMG)
        self.update_property([Gtk.AccessibleProperty.LABEL], ["Image"])

    def do_measure(self, orientation, _for_size):
        size = self.size[orientation == Gtk.Orientation.VERTICAL]
        return size, size, -1, -1

    def do_snapshot(self, snapshot):
        shape, bounds = Gsk.RoundedRect(), Graphene.Rect().init(0, 0, *self.size)
        shape.init_from_rect(bounds, 10)
        snapshot.push_rounded_clip(shape)
        snapshot.append_scaled_texture(self.texture, Gsk.ScalingFilter.TRILINEAR, bounds)
        snapshot.pop()


class ScaleBar(Gtk.Widget):
    """A model's size against the LARGEST one's: dark for what HELD bytes of memory can take, pale for the rest."""

    def __init__(self, size, largest, held):
        super().__init__(hexpand=True, height_request=8)
        self.held, self.whole = min(size, held) / largest, size / largest

    def do_snapshot(self, snapshot):
        width, height = self.get_width(), self.get_height()
        rounded(snapshot, 0, 0, max(4, self.whole * width), height, 3, rgba("ink", 0.2))
        rounded(snapshot, 0, 0, max(4, self.held * width), height, 3, rgba("ink"))


class MapView(Gtk.Widget):
    """The drive map: a row for each layer, a cell for each of its experts."""

    def __init__(self, data, row_height, tallest, numbers=False):
        super().__init__(hexpand=True, has_tooltip=True)
        self.data, self.row_height, self.tallest = data, row_height, tallest
        self.gutter = 30 if numbers else 0
        self.shown = None  # what the texture was drawn from
        self.texture = None
        self.cell = (1, 1, 1)  # device pixels a cell, across and down, and experts a cell
        self.connect("query-tooltip", self.on_tooltip)

    def rows(self):
        return max(len(self.data.layers), 1)

    def do_measure(self, orientation, _for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            return 120, 256 + self.gutter, -1, -1
        tall = int(min(self.row_height * self.rows(), self.tallest))
        return tall, tall, -1, -1

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.CONSTANT_SIZE

    def refresh(self):
        self.queue_draw()

    def scale(self):
        native = self.get_native()
        surface = native.get_surface() if native else None
        return surface.get_scale() if surface else 1.0

    def draw(self, width, height):
        """The cells as a texture of at most WIDTH by HEIGHT device pixels."""
        data, sheet = self.data, color("canvas" if not self.gutter else "sheet")
        experts, rows = data.experts, self.rows()
        bin_ = -(-experts // width)
        columns = -(-experts // bin_)
        down = max(1, height // rows)
        edges = [round(i * width / columns) for i in range(columns + 1)]  # the cells share the width evenly
        self.cell = width / columns, down, bin_
        ink, hot = color("ink"), color("hot")
        # How strongly a cell shows its use: at its full in the last moment, then less, but always told apart.
        levels = 1.0, 0.72, 0.45
        fills = [mix(ink, sheet, 0.10)] * 3 + [mix(over, sheet, level) for over in (ink, hot) for level in levels]
        gap = bytes(sheet) if width // columns >= 3 else b""
        # A line of pixels is made of whole cells, ready for each width that occurs.
        palettes = {wide: [bytes(fill) * (wide - len(gap) // 3) + gap for fill in fills]
                    for wide in {b - a for a, b in zip(edges, edges[1:])}}
        cells = [palettes[b - a] for a, b in zip(edges, edges[1:])]
        newest = max(data.used, default=0)
        now, soon = newest - 1.2, newest - 20
        state, used, out = data.state, data.used, []
        between = bytes(sheet) * width if down >= 4 else b""
        for start in range(0, rows * experts, experts):
            if bin_ == 1:
                picked = range(start, start + experts)
            else:  # the most recent of the experts that share a cell stands for them
                picked = [max(range(c, min(c + bin_, start + experts)), key=used.__getitem__)
                          for c in range(start, start + experts, bin_)]
            line = b"".join([palette[0 if state[c] == UNUSED else
                                     3 * state[c] + (0 if used[c] >= now else 1 if used[c] >= soon else 2)]
                             for c, palette in zip(picked, cells)])
            out.append(line * (down - bool(between)) + between)
        return Gdk.MemoryTexture.new(width, down * rows, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(b"".join(out)),
                                     width * 3)

    def do_snapshot(self, snapshot):
        if not self.data.experts or not self.data.layers:
            return
        scale = self.scale()
        width, height = int((self.get_width() - self.gutter) * scale), int(self.get_height() * scale)
        if width < 8 or height < 8:
            return
        key = self.data.version, id(self.data.state), width, height, color("ink")
        if key != self.shown:
            self.texture, self.shown = self.draw(width, height), key
        across, down = self.texture.get_width() / scale, self.texture.get_height() / scale
        snapshot.append_scaled_texture(self.texture, Gsk.ScalingFilter.NEAREST,
                                       Graphene.Rect().init(self.gutter, 0, across, down))
        if self.gutter:
            each = down / self.rows()
            for row in range(0, self.rows(), 1 if each >= 14 else 5):
                layout = self.create_pango_layout(str(self.data.layers[row]))
                layout.set_font_description(Pango.FontDescription.from_string("Ubuntu Sans Mono, monospace 8"))
                wide, tall = layout.get_pixel_size()
                snapshot.save()
                snapshot.translate(Graphene.Point().init(self.gutter - 8 - wide, row * each + (each - tall) / 2))
                snapshot.append_layout(layout, rgba("ink", 0.6))
                snapshot.restore()

    def on_tooltip(self, _widget, x, y, _keyboard, tooltip):
        data, scale = self.data, self.scale()
        across, down, bin_ = self.cell
        column, row = int((x - self.gutter) * scale // across), int(y * scale // down)
        if not self.texture or x < self.gutter or not 0 <= row < len(data.layers) or column * bin_ >= data.experts:
            return False
        first = column * bin_
        cells = range(row * data.experts + first, row * data.experts + min(first + bin_, data.experts))
        cell = max(cells, key=data.used.__getitem__)
        text = f"Layer {data.layers[row]}, expert {cell % data.experts}\n"
        if data.state[cell] == UNUSED:
            text += "Not used yet"
        else:
            uses, ago = data.uses[cell], int(time.monotonic() - data.used[cell])
            text += (f"Used {uses:,} time{'s' * (uses != 1)}\nLast from "
                     f"{'the SSD' if data.state[cell] == SSD else 'memory'}, "
                     f"{'just now' if ago < 2 else f'{ago} s ago' if ago < 120 else f'{ago // 60} min ago'}")
        tooltip.set_text(text)
        return True


class Swatch(Gtk.Widget):
    def __init__(self, name, alpha):
        super().__init__(width_request=9, height_request=9, valign=Gtk.Align.CENTER)
        self.fill = name, alpha

    def do_snapshot(self, snapshot):
        rounded(snapshot, 0, 0, 9, 9, 2.5, rgba(*self.fill))


def legend(spacing=12):
    box = Adw.WrapBox(child_spacing=spacing, line_spacing=2)
    for text, name, alpha in (("Memory", "ink", 1), ("SSD", "hot", 1), ("Not used", "ink", 0.14)):
        entry = Gtk.Box(spacing=5)
        entry.append(Swatch(name, alpha))
        entry.append(label(text, "caption quiet"))
        box.append(entry)
    return box
