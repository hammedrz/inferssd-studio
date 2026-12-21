# SPDX-License-Identifier: MIT
"""The window's side panels, models and chats at the left and live readings at the right, and the drive map's page."""

import time

from gi.repository import Adw, Gio, GLib, Gtk, Pango

import apps
import system
from instruments import MapView, Meter, Trace, label, legend
from pages import button, count, gigabytes

# ==================================================================== readings, at the right


class Readings(Gtk.Box):
    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_start=14, margin_end=16,
                         margin_top=14, margin_bottom=16)
        self.window, self.monitor, self.last = window, system.Monitor(), 0.0
        self.light = label("●", "caption")
        self.state = label("", "section", ellipsize=Pango.EllipsizeMode.END, hexpand=True)
        status = Gtk.Box(spacing=8)
        status.append(self.light)
        status.append(self.state)
        self.append(status)

        speed = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.speed = label("–", "figure")
        self.speed_note = label("tokens a second", "caption quiet", ellipsize=Pango.EllipsizeMode.END)
        self.trace = Trace()
        self.trace.set_margin_top(10)
        for child in (self.speed, self.speed_note, self.trace):
            speed.append(child)
        self.append(speed)

        tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        top = Gtk.Box()
        top.append(label("Drive map", "section", hexpand=True))
        self.share = label("", "caption mono")
        top.append(self.share)
        tile.append(top)
        self.map = MapView(window.map, 5, 150)
        self.map_note = label("", "caption quiet", wrap=True)
        tile.append(self.map)
        tile.append(self.map_note)
        self.legend = legend()
        tile.append(self.legend)
        self.map_button = Gtk.Button(child=tile, tooltip_text="Open the drive map")
        self.map_button.add_css_class("flat")
        self.map_button.add_css_class("tile")
        self.map_button.connect("clicked", lambda _: window.show_page("map"))
        self.append(self.map_button)

        self.meters = {}
        meters = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for name in ("SSD reads", "Memory", "Processor", "Context"):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            line = Gtk.Box()
            line.append(label(name, "caption", hexpand=True))
            value = label("–", "caption mono", xalign=1)
            line.append(value)
            meter = Meter()
            meter.update_property([Gtk.AccessibleProperty.LABEL], [name])
            box.append(line)
            box.append(meter)
            meters.append(box)
            self.meters[name] = value, meter
        self.append(meters)
        self.today = label("", "caption quiet", wrap=True)
        self.append(self.today)

    def set(self, name, text, fraction, hot=False):
        value, meter = self.meters[name]
        value.set_label(text)
        meter.set(fraction, hot)

    def refresh(self):
        """Follow the engine's state."""
        window = self.window
        engine, chosen = window.engine, window.selected_model()
        text, style = {
            "ready": (f"Serving on {engine.settings.port}" if engine.settings else "", "success"),
            "loading": ("Loading the model", "warning"), "stopping": ("Stopping", "warning"),
            "failed": ("The model did not load", "error")}.get(engine.state, ("Idle", "quiet"))
        for name in ("success", "warning", "error", "quiet"):
            (self.light.add_css_class if name == style else self.light.remove_css_class)(name)
        self.state.set_label(text)
        streams = window.map.experts > 0
        self.map.set_visible(streams)
        self.legend.set_visible(streams)
        self.map_note.set_visible(not streams)
        model = engine.model if engine.state in ("loading", "ready") else chosen
        self.map_note.set_label(
            "This model runs from memory, so it reads nothing from the SSD as it answers."
            if model and not model.experts and engine.state == "ready" else
            "Off in Preferences." if not window.settings.drive_map else
            "Shows which parts of the model come from memory and which from the SSD, once one is loaded.")
        self.show_usage()

    def show_usage(self):
        uses = self.window.usage.total(1).values()
        read, written = sum(u.read for u in uses), sum(u.written for u in uses)
        self.today.set_label(f"Today: {count(read)} tokens read, {count(written)} written" if read else "")

    def sample(self):
        """Bring the figures up to date; the window calls this a few times a second."""
        window, data = self.window, self.window.map
        engine = window.engine
        self.map.refresh()
        share = data.from_memory(live=True)
        share = data.from_memory() if share is None else share
        self.share.set_label("" if share is None else f"{share:.0%} memory")
        now = time.monotonic()
        if now - self.last < 1:
            return
        self.last = now
        answer = window.chat_page.answer
        speed, live = data.speed(), True
        if answer and answer.speed and not answer.done:
            speed = speed or answer.speed
        elif not speed:
            speed, live = window.usage.speed, False
        self.speed.set_label(f"{speed:.1f}" if speed else "–")
        self.speed_note.set_label("tokens a second" + ("" if live or not speed else ", last answer"))
        self.trace.add(speed if live else 0)
        load = self.monitor.processor()
        self.set("Processor", f"{load:.0%}", load)
        used, total = system.memory()
        self.set("Memory", f"{used / 2**30:.1f} of {total / 2**30:.0f} GiB", used / total)
        model = engine.model if engine.state in ("loading", "ready") else window.selected_model()
        reads = self.monitor.drive(model.path if model else None)
        self.set("SSD reads", "–" if reads is None else f"{reads / 1e9:.2f} GB/s",
                 (reads or 0) / (window.drive_speed() or 5e9), hot=True)
        context, taken = engine.context if engine.state == "ready" else 0, window.chat_page.context_used()
        self.set("Context", f"{count(taken)} of {context // 1024}K" if context else "–",
                 taken / context if context else 0)


# ==================================================================== models and chats, at the left


class Rail(Gtk.Box):
    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_start=12, margin_end=8,
                         margin_bottom=12)
        self.window = window
        self.filling = False

        self.models = self.list("rail", self.on_model)
        self.append(self.heading("Models", button(icon="list-add-symbolic", tooltip="Get models", style="flat circular",
                                                  clicked=lambda: window.show_page("models"))))
        scroll = Gtk.ScrolledWindow(child=self.models, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    propagate_natural_height=True, max_content_height=300)
        self.append(scroll)
        self.download = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, visible=False)
        self.download.add_css_class("tile")
        self.download_name = label("", "caption", ellipsize=Pango.EllipsizeMode.END)
        self.download_meter = Meter()
        self.download_note = label("", "caption quiet", ellipsize=Pango.EllipsizeMode.END)
        for child in (self.download_name, self.download_meter, self.download_note):
            self.download.append(child)
        self.append(self.download)

        self.append(self.heading("Chats", button(icon="document-edit-symbolic", tooltip="New chat (Ctrl+N)",
                                                 style="flat circular", clicked=window.new_chat)))
        self.chats = self.list("rail chats", self.on_chat)
        self.chats.set_placeholder(label("Your chats are kept here, on this computer.", "caption quiet", wrap=True,
                                         margin_start=10, margin_end=10, margin_top=4))
        self.append(Gtk.ScrolledWindow(child=self.chats, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True))

        self.open_heading = self.heading("Open with this model")
        self.append(self.open_heading)
        self.chips = Adw.WrapBox(child_spacing=6, line_spacing=6, margin_start=4)
        self.append(self.chips)

    @staticmethod
    def list(style, activated):
        widget = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        for name in style.split():
            widget.add_css_class(name)
        widget.connect("row-activated", lambda _, row: activated(row.item))
        return widget

    @staticmethod
    def heading(text, action=None):
        box = Gtk.Box(margin_start=10, margin_top=8, height_request=30)
        box.append(label(text, "section", hexpand=True))
        if action:
            box.append(action)
        return box

    def show_models(self):
        window, engine = self.window, self.window.engine
        chosen = window.selected_model()
        running = engine.model.path if engine.state in ("loading", "ready", "stopping") and engine.model else None
        self.models.remove_all()
        # The loaded model comes first: the list scrolls, and it should not be out of sight.
        for model in sorted(window.models, key=lambda m: m.path != running):
            facts = " · ".join(filter(None, (gigabytes(model.size), model.quantization.removeprefix("UD-"))))
            on = model.path == running
            if on:
                facts = {"ready": "Loaded", "loading": "Loading", "stopping": "Stopping"}[engine.state] + " · " + facts
            texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, margin_top=7, margin_bottom=7)
            texts.append(label(model.title, "", ellipsize=Pango.EllipsizeMode.END))
            texts.append(label(facts, "caption quiet", ellipsize=Pango.EllipsizeMode.END))
            box = Gtk.Box(spacing=6, margin_start=12, margin_end=7)
            box.append(texts)
            if on and engine.state == "loading":
                box.append(Adw.Spinner(width_request=16, height_request=16))
            if on:
                action = button(icon="media-eject-symbolic" if engine.state == "ready" else "process-stop-symbolic",
                                tooltip="Eject" if engine.state == "ready" else "Cancel", style="flat circular",
                                clicked=window.eject)
                action.set_sensitive(engine.state != "stopping")
            else:
                action = button(icon="media-playback-start-symbolic", tooltip=f"Load {model.title}",
                                style="flat circular", clicked=lambda m=model: window.load_model(m))
                action.set_sensitive(engine.state != "stopping")
            box.append(action)
            row = Gtk.ListBoxRow(child=box, tooltip_text=model.name)
            row.item = model
            self.models.append(row)
            if model is chosen:
                self.models.select_row(row)
        if not window.models:
            get = button("Get a model", style="chip", clicked=lambda: window.show_page("models"))
            get.set_halign(Gtk.Align.START)
            row = Gtk.ListBoxRow(child=get, activatable=False, selectable=False)
            self.models.append(row)

    def on_model(self, model):
        """A click chooses the model that Load, and the next start, takes."""
        self.window.choose_model(model)

    def show_chats(self):
        page = self.window.chat_page
        self.chats.remove_all()
        for chat in self.window.chats.items:
            box = Gtk.Box(spacing=6, margin_start=12, margin_end=5, margin_top=3, margin_bottom=3)
            box.append(label(chat.name(), ellipsize=Pango.EllipsizeMode.END, hexpand=True))
            menu = Gio.Menu()
            for text, action in (("Rename…", "win.rename-chat"), ("Copy as Markdown", "win.copy-chat"),
                                 ("Delete…", "win.delete-chat")):
                item = Gio.MenuItem.new(text, None)
                item.set_action_and_target_value(action, GLib.Variant.new_string(chat.id))
                menu.append_item(item)
            more = Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=menu, valign=Gtk.Align.CENTER,
                                  tooltip_text="More")
            more.add_css_class("flat")
            more.add_css_class("circular")
            more.add_css_class("quiet")
            box.append(more)
            row = Gtk.ListBoxRow(child=box)
            row.item = chat
            self.chats.append(row)
            if chat is page.chat:
                self.chats.select_row(row)

    def on_chat(self, chat):
        self.window.open_chat(chat)

    def show_apps(self):
        found = [a for a in apps.APPS if a.path()]
        ready = self.window.engine.state == "ready"
        self.open_heading.set_visible(bool(found))
        self.chips.remove_all()
        for app in found:
            chip = button(app.name, style="chip", tooltip=f"Open {app.name} with this model" if ready
                          else "Load a model first", clicked=lambda a=app: self.window.apps_page.on_open(a))
            chip.set_sensitive(ready)
            self.chips.append(chip)

    def show_download(self):
        active = next((d for d in self.window.downloads.items if d.state in ("downloading", "queued")), None)
        self.download.set_visible(bool(active))
        if active:
            have, size = active.on_disk(), active.size
            self.download_name.set_label(f"Downloading {active.name}")
            self.download_meter.set(have / size if size else 0)
            rate = f" · {active.speed / 1e6:.0f} MB/s" if active.speed else ""
            self.download_note.set_label(f"{gigabytes(have)} of {gigabytes(size)}{rate}")


# ==================================================================== the drive map's own page


class MapPage(Adw.Bin):
    def __init__(self, window):
        super().__init__()
        self.window = window
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20, margin_top=28, margin_bottom=28,
                      margin_start=28, margin_end=28)
        self.title = label("Drive map", "title-2", wrap=True)
        about = label("Each row is a layer of the model and each cell one of its experts. A cell lights up when a token "
                      "uses that expert. Orange ones had to come from the SSD; the others were already in memory.",
                      "quiet", wrap=True, max_width_chars=90, margin_top=4)
        head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        head.append(self.title)
        head.append(about)
        box.append(head)
        self.stats = {}
        figures = Adw.WrapBox(child_spacing=36, line_spacing=14)
        for name in ("From memory", "Read from the SSD", "Experts used", "Tokens a second"):
            stat = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            value = label("–", "title-2 mono")
            stat.append(value)
            stat.append(label(name, "caption quiet"))
            figures.append(stat)
            self.stats[name] = value
        box.append(figures)
        self.map = MapView(window.map, 14, 640, numbers=True)
        box.append(self.map)
        box.append(legend(18))
        box.append(label("inferssd reports where each expert came from when it was used, not when memory lets one go "
                         "again. An expert that last came from the SSD may be in memory now, or the other way round.",
                         "caption quiet", wrap=True, max_width_chars=100))
        self.empty = Adw.StatusPage(icon_name="drive-harddisk-solidstate-symbolic", title="Nothing to map yet")
        self.pages = Gtk.Stack()
        self.pages.add_named(Gtk.ScrolledWindow(child=box, hscrollbar_policy=Gtk.PolicyType.NEVER), "map")
        self.pages.add_named(self.empty, "empty")
        self.set_child(self.pages)

    def refresh(self):
        window, data = self.window, self.window.map
        self.pages.set_visible_child_name("map" if data.experts else "empty")
        model = window.engine.model
        if data.experts and model:
            self.title.set_label(model.title)
            self.map.queue_resize()
        elif not window.settings.drive_map:
            self.empty.set_description("The drive map is off in Preferences.")
        elif window.engine.state == "ready" and model and not model.experts:
            self.empty.set_description("This model runs from memory. Load a mixture-of-experts model, one that streams "
                                       "from the SSD, to see it work.")
        else:
            self.empty.set_description("Load a model that streams from the SSD, and ask it something.")

    def sample(self):
        data = self.window.map
        if not data.experts:
            return
        self.map.refresh()
        share, speed, cells = data.from_memory(), data.speed(), len(data.state)
        self.stats["From memory"].set_label("–" if share is None else f"{share:.0%}")
        self.stats["Read from the SSD"].set_label(gigabytes(data.read) if data.read else "–")
        self.stats["Experts used"].set_label(f"{data.seen:,} of {cells:,}")
        self.stats["Tokens a second"].set_label(f"{speed:.1f}" if speed else "–")
