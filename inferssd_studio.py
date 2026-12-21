#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""InferSSD Studio: download a mixture-of-experts model whose experts stay on the SSD, chat with it, serve it.

A GTK window around one inferssd server (engine.py): models and chats at the left (panels.py), the page in use
in the middle (chatview.py, pages.py, and the Server page here), and live readings at the right.
An unofficial app, not affiliated with WiCi AI, the authors of InferSSD.
"""

import os
import secrets
import shlex
import shutil
import signal
import sys
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GLibUnix, GObject, Gtk  # noqa: E402

try:
    gi.require_version("Secret", "1")
    from gi.repository import Secret
except (ImportError, ValueError):
    Secret = None  # without libsecret, an access token lasts until the app closes

sys.path.insert(0, str(Path(__file__).resolve().parent))
import style  # noqa: E402
from apps import Server  # noqa: E402
from chat import Chat, Chats  # noqa: E402
from chatview import ChatPage  # noqa: E402
from drivemap import DriveMap  # noqa: E402
from engine import (DATA_DIR, SUPPORTED_ARCHITECTURES, USAGE_DIR, Engine, Settings, expert_layers,  # noqa: E402
                    find_inferssd, find_models, inferssd_at, lan_address, model_shards)
from hub import Downloads  # noqa: E402
from pages import (AppsPage, EnginePage, ModelsPage, PreferencesDialog, Rows, background, count,  # noqa: E402
                   gigabytes, row, tilde)
from panels import MapPage, Rail, Readings  # noqa: E402
from system import UsageLog, drives, machine  # noqa: E402

APP_ID = "io.github.hammedrz.InferSSDStudio"
VERSION = "0.3.0"
WEBSITE = "https://github.com/hammedrz/inferssd-studio"
LOG_LIMIT = 300_000  # characters of server log kept in the window
CPUS = os.cpu_count() or 8


def copy_button(get_text, window):
    button = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Copy")
    button.add_css_class("flat")

    def copy(_):
        window.get_clipboard().set(get_text())
        window.toast("Copied")

    button.connect("clicked", copy)
    return button


class Window(Adw.ApplicationWindow):
    PAGES = (("chat", "Chat", "user-available-symbolic"), ("models", "Models", "drive-harddisk-solidstate-symbolic"),
             ("map", "Drive map", "view-grid-symbolic"), ("apps", "Apps", "application-x-executable-symbolic"),
             ("serve", "Server", "network-server-symbolic"), ("engine", "Engine", "applications-engineering-symbolic"))

    def __init__(self, app):
        super().__init__(application=app, title="InferSSD Studio", default_width=1360, default_height=860,
                         width_request=360, height_request=360)
        self.settings = Settings.load()
        self.engine = Engine(lambda s, d: GLib.idle_add(self.on_engine_state, s, d), self.queue_log)
        self.map = DriveMap()
        self.chats = Chats(DATA_DIR / "chats")
        self.models = []
        self.support = SUPPORTED_ARCHITECTURES, False  # of the inferssd in use; refresh_models asks it
        self.next_model = None  # to load once the one now loaded has stopped
        self.building = False  # the engine is being replaced, so nothing can be loaded
        self.closing = False
        self.preferences = None
        self.pending_log = []
        self.log_lock = threading.Lock()
        self.usage = UsageLog(USAGE_DIR)
        self.usage.update()
        self.hub_token = os.environ.get("HF_TOKEN", "")
        self.download_event = False  # a progress update is on its way to the main loop
        self.download_states = None
        self.inhibitor = 0
        self.downloads = Downloads(DATA_DIR / "downloads.json", self.queue_downloads,
                                   lambda d: GLib.idle_add(self.on_downloaded, d), lambda: self.hub_token)
        self.styles = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), self.styles,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Adw.StyleManager.get_default().connect("notify::dark", self.on_dark)
        self.apply_theme()
        self.on_dark()
        self.add_actions()

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120,
                               overflow=Gtk.Overflow.HIDDEN, margin_start=4, margin_end=4, margin_bottom=8)
        self.stack.add_css_class("sheet")
        self.chat_page = ChatPage(self)
        self.models_page = ModelsPage(self)
        self.map_page = MapPage(self)
        self.apps_page = AppsPage(self)
        self.engine_page = EnginePage(self)
        for name, page in (("chat", self.chat_page), ("models", self.models_page), ("map", self.map_page),
                           ("apps", self.apps_page), ("serve", self.build_serve_page()),
                           ("engine", self.engine_page)):
            self.stack.add_named(page, name)

        self.rail = Rail(self)
        self.readings = Readings(self)
        self.right = Adw.OverlaySplitView(content=self.stack, sidebar_position=Gtk.PackType.END,
                                          min_sidebar_width=290, max_sidebar_width=290, sidebar=Gtk.ScrolledWindow(
                                              child=self.readings, hscrollbar_policy=Gtk.PolicyType.NEVER))
        self.left = Adw.OverlaySplitView(content=self.right, sidebar=self.rail, min_sidebar_width=250,
                                         max_sidebar_width=280)
        self.toasts = Adw.ToastOverlay(child=self.left)
        view = Adw.ToolbarView(content=self.toasts)
        header = Adw.HeaderBar()
        self.tabs = self.build_tabs(icons=False)
        header.set_title_widget(self.tabs)
        for split, pack, icon, tip in ((self.left, header.pack_start, "sidebar-show-symbolic", "Models and chats (F9)"),
                                       (self.right, header.pack_end, "sidebar-show-right-symbolic", "Readings (F10)")):
            toggle = Gtk.ToggleButton(icon_name=icon, tooltip_text=tip)
            split.bind_property("show-sidebar", toggle, "active",
                                GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)
            pack(toggle)
        menu = Gio.Menu()
        for entries in ((("New chat", "win.new-chat"),),
                        (("Refresh models", "win.refresh"), ("Add model folder…", "win.add-folder"),
                         ("Open server run folder", "win.open-run"), ("Engine's own chat page", "win.web-chat")),
                        (("Preferences", "win.preferences"), ("About InferSSD Studio", "win.about"))):
            section = Gio.Menu()
            for text, action in entries:
                section.append(text, action)
            menu.append_section(None, section)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Menu"))
        view.add_top_bar(header)
        self.small_tabs = self.build_tabs(icons=True)
        self.small_tabs.set_halign(Gtk.Align.CENTER)
        self.small_tabs.set_margin_bottom(6)
        self.small_tabs.set_visible(False)
        view.add_bottom_bar(self.small_tabs)
        self.set_content(view)
        for condition, setters in (
                ("max-width: 1120px", ((self.right, "collapsed", True), (self.right, "show-sidebar", False))),
                ("max-width: 800px", ((self.right, "collapsed", True), (self.right, "show-sidebar", False),
                                      (self.left, "collapsed", True), (self.left, "show-sidebar", False),
                                      (self.tabs, "visible", False), (self.small_tabs, "visible", True)))):
            narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(condition))
            for target, name, value in setters:
                narrow.add_setter(target, name, value)
            self.add_breakpoint(narrow)

        self.connect("close-request", self.on_close_request)
        GLib.timeout_add(200, self.flush_log)
        GLib.timeout_add(250, self.sample)
        self.show_page("chat")
        self.rail.show_chats()
        self.show_usage()
        self.follow_engine()
        self.show_downloads()
        self.load_token()
        self.refresh_models(first=True)
        if not self.installation():
            self.toast("inferssd was not found: install it, or choose its folder, on the Engine page", timeout=8)
        elif self.settings.check_updates:
            self.engine_page.on_check(quiet=True)

    # ---------------------------------------------------------------- frame

    def add_actions(self):
        actions = [("refresh", lambda: self.refresh_models(tell=True)), ("add-folder", self.on_add_folder),
                   ("open-run", self.on_open_run), ("about", self.on_about), ("new-chat", self.new_chat),
                   ("web-chat", self.on_web_chat), ("preferences", self.on_preferences),
                   ("left", lambda: self.left.set_show_sidebar(not self.left.get_show_sidebar())),
                   ("right", lambda: self.right.set_show_sidebar(not self.right.get_show_sidebar()))]
        actions += [(f"show-{name}", lambda n=name: self.show_page(n)) for name, _, _ in self.PAGES]
        for name, handler in actions:
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda *_, h=handler: h())
            self.add_action(action)
        for name, handler in (("show-model", self.on_show_model), ("copy-command", self.on_copy_command),
                              ("trash-model", self.on_trash_model), ("rename-chat", self.on_rename_chat),
                              ("copy-chat", self.on_copy_chat), ("delete-chat", self.on_delete_chat)):
            action = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            action.connect("activate", lambda _, value, h=handler: h(value.get_string()))
            self.add_action(action)
        # In the capture phase, so that a text field with the focus does not take them.
        keys = Gtk.ShortcutController(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        pairs = [(f"<Control>{i}", f"show-{name}") for i, (name, _, _) in enumerate(self.PAGES, 1)]
        for trigger, name in pairs + [("<Control>n", "new-chat"), ("<Control>comma", "preferences"), ("F9", "left"),
                                      ("F10", "right"), ("F5", "refresh")]:
            keys.add_shortcut(Gtk.Shortcut(trigger=Gtk.ShortcutTrigger.parse_string(trigger),
                                           action=Gtk.NamedAction.new(f"win.{name}")))
        self.add_controller(keys)

    def build_tabs(self, icons):
        group = Adw.ToggleGroup(css_classes=["round"])
        for number, (name, title, icon) in enumerate(self.PAGES, 1):
            toggle = Adw.Toggle(name=name, tooltip=f"{title} (Ctrl+{number})" if icons else f"Ctrl+{number}")
            if icons:
                toggle.set_icon_name(icon)
            else:
                toggle.set_label(title)
            group.add(toggle)
        group.connect("notify::active-name", lambda g, _: self.show_page(g.get_active_name()))
        return group

    def show_page(self, name):
        if name == self.stack.get_visible_child_name() and name == self.tabs.get_active_name():
            return
        self.stack.set_visible_child_name(name)
        self.tabs.set_active_name(name)
        self.small_tabs.set_active_name(name)
        if self.left.get_collapsed():
            self.left.set_show_sidebar(False)
        if name in ("map", "apps", "engine"):
            {"map": self.map_page, "apps": self.apps_page, "engine": self.engine_page}[name].refresh()

    def set_update_mark(self, available):
        """Mark the Engine tab when there is an update."""
        for group in (self.tabs, self.small_tabs):
            toggle = group.get_toggle_by_name("engine")
            toggle.set_tooltip("An update is available" if available else "Ctrl+6")
            if group is self.tabs:
                toggle.set_label("Engine •" if available else "Engine")

    def sample(self):
        self.map.update()
        if self.usage.update():
            self.show_usage()
        self.readings.sample()
        if self.stack.get_visible_child_name() == "map":
            self.map_page.sample()
        return True

    def on_dark(self, *_):
        self.styles.load_from_string(style.css())

    def set_setting(self, name, value):
        setattr(self.settings, name, value)
        self.settings.save()
        if name == "drive_map":
            self.readings.refresh()
            self.update_banner()

    def on_preferences(self):
        self.preferences = PreferencesDialog(self)
        self.preferences.connect("closed", lambda _: setattr(self, "preferences", None))
        self.preferences.present(self)

    # ---------------------------------------------------------------- pages

    def build_serve_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.banner = Adw.Banner(title="Settings changed. Reload the model to apply them.", button_label="Reload")
        self.banner.connect("button-clicked", lambda _: self.reload())
        box.append(self.banner)
        page = Adw.PreferencesPage(vexpand=True)
        box.append(page)

        api = Adw.PreferencesGroup(title="OpenAI-Compatible API",
                                   description="Any OpenAI client can use the loaded model at these addresses.")
        self.state_row = Adw.ActionRow(title="Status")
        self.url_row = Adw.ActionRow(title="Base URL", subtitle_selectable=True)
        self.url_row.add_suffix(copy_button(lambda: self.base_url(), self))
        self.model_row = Adw.ActionRow(title="Model ID", subtitle_selectable=True)
        self.model_row.add_suffix(copy_button(lambda: self.model_row.get_subtitle(), self))
        self.lan_row = Adw.ActionRow(title="Local network URL", subtitle_selectable=True)
        self.lan_row.add_suffix(copy_button(lambda: self.lan_row.get_subtitle(), self))
        for row in (self.state_row, self.url_row, self.model_row, self.lan_row):
            api.add(row)
        page.add(api)

        s = self.settings
        server = Adw.PreferencesGroup(title="Server Settings",
                                      description="These apply when the model is loaded or reloaded.")
        self.port_row = Adw.SpinRow.new_with_range(1024, 65535, 1)
        self.port_row.set_title("Port")
        self.port_row.set_value(s.port)
        self.context_row = Adw.SpinRow.new_with_range(0, 1048576, 1024)
        self.context_row.set_title("Context length")
        self.context_row.set_subtitle("Tokens of conversation the server keeps; more uses more RAM. 0 takes "
                                      "as many as inferssd finds memory for")
        self.context_row.set_value(s.context)
        self.limit_row = Adw.SwitchRow(title="Limit memory", active=s.memory_limit,
                                       subtitle="Without a limit the expert cache uses the RAM that is free")
        self.memory_row = Adw.SpinRow.new_with_range(2, 256, 1)
        self.memory_row.set_title("Memory limit (GiB)")
        self.memory_row.set_value(s.memory_gib)
        self.headroom_row = Adw.SpinRow.new_with_range(0, 256, 1)
        self.headroom_row.set_title("Memory kept free (GiB)")
        self.headroom_row.set_subtitle("RAM the expert cache leaves for the rest of the model; 0 sizes it "
                                       "for the model on a CPU-only engine")
        self.headroom_row.set_value(s.headroom_gib)
        self.threads_row = Adw.SpinRow.new_with_range(0, CPUS, 1)
        self.threads_row.set_title("CPU threads")
        self.threads_row.set_subtitle("0 lets inferssd choose for this machine")
        self.threads_row.set_value(s.threads)
        self.cache_row = Adw.SwitchRow(title="Disk prompt cache", active=s.prompt_cache,
                                       subtitle="Keeps prompt state across restarts; writes up to 16 GiB "
                                                "a model to the system drive")
        self.vision_row = Adw.SwitchRow(title="Image input", active=s.vision,
                                        subtitle="For models downloaded with their image file (mmproj); uses more "
                                                 "memory")
        self.key_row = Adw.PasswordEntryRow(title="API key (optional)", text=s.api_key)
        generate = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER,
                              tooltip_text="Generate a key")
        generate.add_css_class("flat")
        generate.connect("clicked", lambda _: self.key_row.set_text("sk-" + secrets.token_urlsafe(24)))
        self.key_row.add_suffix(generate)
        self.key_row.add_suffix(copy_button(lambda: self.key_row.get_text(), self))
        for row in (self.port_row, self.context_row, self.limit_row, self.memory_row, self.headroom_row,
                    self.threads_row, self.vision_row, self.cache_row, self.key_row):
            server.add(row)
        page.add(server)

        self.usage_group = Adw.PreferencesGroup(title="Token Use", description="Requests to the model, counted on this "
                                                "computer only.")
        self.period = Gtk.DropDown.new_from_strings(["Today", "Last 7 days", "Last 30 days"])
        self.period.set_valign(Gtk.Align.CENTER)
        self.period.connect("notify::selected", lambda *_: self.show_usage())
        self.usage_group.set_header_suffix(self.period)
        self.usage_rows = Rows(self.usage_group)

        network = Adw.PreferencesGroup(title="Local Network",
                                       description="Other devices on your network reach the API through this "
                                                   "port. Set an API key before turning it on.")
        self.lan_switch = Adw.SwitchRow(title="Serve on local network", active=s.lan)
        self.lan_port_row = Adw.SpinRow.new_with_range(1024, 65535, 1)
        self.lan_port_row.set_title("Network port")
        self.lan_port_row.set_value(s.lan_port)
        network.add(self.lan_switch)
        network.add(self.lan_port_row)
        page.add(network)
        page.add(self.usage_group)

        example = Adw.PreferencesGroup(title="Example Request")
        copy_example = copy_button(lambda: self.example_buffer.get_text(*self.example_buffer.get_bounds(), False),
                                   self)
        example.set_header_suffix(copy_example)
        self.example_buffer = Gtk.TextBuffer()
        view = Gtk.TextView(buffer=self.example_buffer, editable=False, monospace=True,
                            wrap_mode=Gtk.WrapMode.CHAR)
        view.add_css_class("example-view")
        view.add_css_class("card")
        example.add(view)
        page.add(example)

        logs = Adw.PreferencesGroup(title="Server Log")
        clear = Gtk.Button(icon_name="edit-clear-all-symbolic", tooltip_text="Clear", valign=Gtk.Align.CENTER)
        clear.add_css_class("flat")
        clear.connect("clicked", lambda _: self.log_buffer.set_text(""))
        logs.set_header_suffix(clear)
        self.log_buffer = Gtk.TextBuffer()
        self.log_end = self.log_buffer.create_mark("end", self.log_buffer.get_end_iter(), False)
        self.log_view = Gtk.TextView(buffer=self.log_buffer, editable=False, monospace=True,
                                     wrap_mode=Gtk.WrapMode.CHAR, cursor_visible=False)
        self.log_view.add_css_class("log-view")
        self.log_scroll = Gtk.ScrolledWindow(child=self.log_view, min_content_height=320)
        self.log_scroll.add_css_class("card")
        logs.add(self.log_scroll)
        page.add(logs)

        for row in (self.port_row, self.context_row, self.memory_row, self.headroom_row, self.threads_row,
                    self.lan_port_row):
            row.connect("notify::value", self.on_setting_changed)
        for row in (self.limit_row, self.vision_row, self.cache_row, self.lan_switch):
            row.connect("notify::active", self.on_setting_changed)
        self.key_row.connect("changed", self.on_setting_changed)
        self.memory_row.set_sensitive(s.memory_limit)
        return box

    # ---------------------------------------------------------------- models

    def refresh_models(self, first=False, tell=False):
        """Search the model folders again; TELL names what is hidden, FIRST is the search at start."""
        installation, folders = self.installation(), list(self.settings.model_dirs)

        def scan():
            support = installation.support() if installation else (SUPPORTED_ARCHITECTURES, False)
            return support, find_models(folders)

        def done(result, error):
            if error:
                self.toast(f"The model folders could not be read: {error}", timeout=6)
                return
            self.support = result[0]
            self.show_models(result[1], tell)
            self.models_page.load_speeds()
            chosen = self.find_model(self.settings.model)
            if first and self.settings.autoload and self.engine.state == "stopped" and chosen:
                self.load_model(chosen)

        background(scan, done)

    def show_models(self, models, tell=False):
        self.models = [m for m in models if m.supported(*self.support)]
        skipped = [m for m in models if not m.supported(*self.support)]
        self.follow_engine()
        if tell and skipped:
            self.toast(f"Hidden: {', '.join(m.name for m in skipped)} (your inferssd does not run "
                       f"{'it' if len(skipped) == 1 else 'them'} as a chat model)", timeout=6)

    def load_model(self, model):
        """Load MODEL, in place of the one that is loaded."""
        if self.building:
            self.toast("The engine is being built; load a model when that is done")
            return
        self.settings.model = model.path
        self.settings.save()
        if self.engine.state in ("loading", "ready"):
            self.next_model = model  # on_engine_state starts it once the other has stopped
            threading.Thread(target=self.engine.stop, daemon=True).start()
        elif self.engine.state == "stopping":
            self.next_model = model
        else:
            self.start_model(model)
        self.follow_engine()

    def start_model(self, model):
        try:
            self.engine.start(model, self.settings)
        except (RuntimeError, OSError) as error:
            self.toast(str(error), timeout=6)

    def eject(self):
        self.next_model = None
        if self.engine.state in ("loading", "ready"):
            threading.Thread(target=self.engine.stop, daemon=True).start()

    def reload(self):
        self.load_model(self.selected_model() or self.engine.model)

    def selected_model(self):
        """The model that Load and the next start take: the last one chosen, or the first there is."""
        return self.find_model(self.settings.model) or (self.models[0] if self.models else None)

    def choose_model(self, model):
        if model.path != self.settings.model:
            self.settings.model = model.path
            self.settings.save()
            self.update_banner()
            self.update_api_rows()
            self.chat_page.refresh()
            self.readings.refresh()

    def choose_folder(self, title, done):
        dialog = Gtk.FileDialog(title=title)

        def chosen(dialog, result):
            try:
                path = dialog.select_folder_finish(result).get_path()
            except GLib.Error:
                return
            if path:
                done(path)

        dialog.select_folder(self, None, chosen)

    def on_add_folder(self):
        self.choose_folder("Add a folder with GGUF models", self.add_folder)

    def add_folder(self, path):
        if path not in self.settings.model_dirs:
            self.settings.model_dirs.append(path)
            self.settings.save()
        self.refresh_preferences()
        self.refresh_models()

    def refresh_preferences(self):
        if self.preferences:
            self.preferences.refresh()

    def find_model(self, path):
        return next((m for m in self.models if m.path == path), None)

    def on_show_model(self, path):
        Gtk.FileLauncher.new(Gio.File.new_for_path(path)).open_containing_folder(self, None, None, None)

    def on_copy_command(self, path):
        installation = self.installation()
        name = str(installation.launcher) if installation else "inferssd"
        resources = [] if not installation or installation.released() else ["--resources", str(installation.resources)]
        self.copy(shlex.join([name, "serve", "-m", path, *resources]))

    def on_trash_model(self, path):
        model = self.find_model(path)
        if not model:
            return
        if self.engine.state not in ("stopped", "failed") and self.engine.model.path == path:
            self.toast("Eject the model first")
            return

        def confirmed():
            try:
                for shard in model_shards(path):
                    Gio.File.new_for_path(str(shard)).trash(None)
            except GLib.Error as error:
                self.toast(f"It could not be moved to the Trash: {error.message}", timeout=6)
            self.refresh_models()

        self.confirm(f"Move {model.title} to the Trash?", f"It takes {gigabytes(model.size)}. The space is free again "
                     "when you empty the Trash.", "Move to Trash", confirmed)

    # ---------------------------------------------------------------- downloads

    def free_space(self, folder):
        """The space on the drive that holds FOLDER, which need not exist yet; None when it cannot be told."""
        folder = Path(folder)
        while not folder.exists() and folder != folder.parent:
            folder = folder.parent
        try:
            return shutil.disk_usage(folder)
        except OSError:
            return None

    def set_download_dir(self, path):
        self.settings.download_dir = path
        self.settings.save()
        self.refresh_preferences()
        self.models_page.show_space()

    def start_download(self, repository, variant, name, projector=None):
        folder = self.settings.download_dir
        self.downloads.add(repository, variant, name, folder, projector)
        if folder not in self.settings.model_dirs:
            self.settings.model_dirs.append(folder)
            self.settings.save()
        self.toast(f"Downloading {name} {variant.label}")

    def queue_downloads(self):
        """From the download threads: bring the page up to date once, however many calls arrive meanwhile."""
        if not self.download_event:
            self.download_event = True
            GLib.idle_add(self.show_downloads)

    def show_downloads(self):
        self.download_event = False
        states = [(id(d), d.state) for d in self.downloads.items]
        if states != self.download_states:
            self.download_states = states
            self.models_page.show_downloads()
        else:
            self.models_page.show_progress()
        self.rail.show_download()
        running = self.downloads.active()
        app = self.get_application()
        if running and not self.inhibitor:
            self.inhibitor = app.inhibit(self, Gtk.ApplicationInhibitFlags.SUSPEND, "Downloading a model")
        elif not running and self.inhibitor:
            app.uninhibit(self.inhibitor)
            self.inhibitor = 0
        return False

    def on_downloaded(self, download):
        self.toast(f"{download.name} is ready to load")
        note = Gio.Notification.new(f"{download.name} is downloaded")
        note.set_body("It is ready to load in InferSSD Studio.")
        self.get_application().send_notification(None, note)
        if not self.models:
            self.settings.model = str(download.first_file())
            self.settings.save()
        self.refresh_models()
        return False

    # ---- the Hugging Face token, in the desktop's keyring

    def token_schema(self):
        return Secret.Schema.new(APP_ID, Secret.SchemaFlags.NONE, {"service": Secret.SchemaAttributeType.STRING})

    def load_token(self):
        if not Secret:
            return

        def done(_source, result):
            try:
                token = Secret.password_lookup_finish(result)
            except GLib.Error:
                return
            if token:
                self.hub_token = token

        Secret.password_lookup(self.token_schema(), {"service": "huggingface.co"}, None, done)

    def save_token(self, token):
        self.hub_token = token
        if not Secret:
            self.toast("Kept until the app closes: this system has no keyring library")
            return

        def done(_source, result):
            try:
                (Secret.password_store_finish if token else Secret.password_clear_finish)(result)
                self.toast("Token saved in your keyring" if token else "Token removed")
            except GLib.Error as error:
                self.toast(f"The keyring refused it, so it is kept until the app closes: {error.message}", timeout=6)

        where = self.token_schema(), {"service": "huggingface.co"}
        if token:
            Secret.password_store(*where, Secret.COLLECTION_DEFAULT, "Hugging Face token for InferSSD Studio", token,
                                  None, done)
        else:
            Secret.password_clear(*where, None, done)

    # ---------------------------------------------------------------- inferssd

    def installation(self):
        return find_inferssd(self.settings.inferssd_dir)

    def set_inferssd(self, folder):
        self.settings.inferssd_dir = folder
        self.settings.save()
        self.engine_page.status = None  # it was about the other installation
        self.set_update_mark(False)
        self.engine_page.refresh()
        if self.installation():
            self.refresh_models()
        elif not folder:
            self.toast("No inferssd found automatically: choose its folder")

    def on_choose_inferssd(self):
        def chosen(path):
            if inferssd_at(path):
                self.set_inferssd(path)
            else:
                self.toast("No inferssd in that folder: it needs venv/bin/inferssd or .venv/bin/inferssd, "
                           "and engine-resources.json", timeout=6)
        self.choose_folder("Choose the inferssd folder", chosen)

    def on_update_running(self, running, checkout):
        """An update began or ended; a checkout's replaces the engine in use, so no model can load meanwhile."""
        self.building = running and checkout
        app = self.get_application()
        if running:
            self.update_inhibitor = app.inhibit(self, Gtk.ApplicationInhibitFlags.SUSPEND, "Building inferssd")
        elif self.update_inhibitor:
            app.uninhibit(self.update_inhibitor)

    def drive_speed(self):
        """The fastest read inferssd measured of this machine's drives, bytes a second, or 0."""
        if not hasattr(self, "_drive_speed"):
            self._drive_speed = max((speed for _, speed in drives(machine())), default=0)
        return self._drive_speed

    # ---------------------------------------------------------------- engine

    def on_engine_state(self, state, detail):
        engine = self.engine
        if state == "loading":
            self.usage.speed = None  # it was another model's
            layers = expert_layers(engine.model.path) if engine.model.experts and engine.settings.drive_map else []
            self.map.reset(engine.run_dir / "native-events.jsonl" if layers else None, layers,
                           engine.model.experts if layers else 0)
        elif state == "failed":
            toast = Adw.Toast(title="The model did not load", button_label="Show log", action_name="win.show-serve")
            self.toasts.add_toast(toast)
        if state in ("stopped", "failed"):
            following, self.next_model = self.next_model, None
            if self.closing:
                self.close_now()
                return False
            if following:
                self.start_model(following)
        self.follow_engine()
        return False

    def follow_engine(self):
        """Bring every part that shows the engine's state, or the models there are, up to date."""
        self.rail.show_models()
        self.rail.show_apps()
        self.chat_page.refresh()
        self.readings.refresh()
        self.map_page.refresh()
        self.apps_page.refresh()
        self.engine_page.refresh()
        self.models_page.refresh()
        self.update_api_rows()
        self.update_banner()

    # ---------------------------------------------------------------- chats

    def new_chat(self):
        self.show_page("chat")
        self.chat_page.open(Chat())
        self.rail.show_chats()

    def open_chat(self, chat):
        self.show_page("chat")
        if chat is not self.chat_page.chat:
            self.chat_page.open(chat)
            self.rail.show_chats()

    def find_chat(self, id_):
        return next((c for c in self.chats.items if c.id == id_), None)

    def on_rename_chat(self, id_):
        chat = self.find_chat(id_)
        entry = Gtk.Entry(text=chat.name(), activates_default=True)
        dialog = Adw.AlertDialog(heading="Rename the chat", extra_child=entry, default_response="go",
                                 close_response="keep")
        dialog.add_response("keep", "Cancel")
        dialog.add_response("go", "Rename")
        dialog.set_response_appearance("go", Adw.ResponseAppearance.SUGGESTED)

        def answered(_, response):
            if response == "go":
                chat.title = entry.get_text().strip()
                self.chat_page.save(chat, touch=False)

        dialog.connect("response", answered)
        dialog.present(self)

    def on_copy_chat(self, id_):
        self.copy(self.find_chat(id_).markdown())

    def on_delete_chat(self, id_):
        chat = self.find_chat(id_)

        def confirmed():
            try:
                self.chats.delete(chat)
            except OSError as error:
                self.toast(f"The chat could not be deleted: {error}", timeout=6)
                return
            if self.chat_page.answering is chat:
                self.chat_page.stop()
            if self.chat_page.chat is chat:
                self.chat_page.open(Chat())
            self.rail.show_chats()

        self.confirm("Delete this chat?", f"“{chat.name()}” cannot be brought back.", "Delete", confirmed)

    def on_web_chat(self):
        """The chat page built into the engine, which earlier versions of Studio used and which keeps those chats."""
        if self.engine.state != "ready":
            self.toast("Load a model first: the engine serves this page")
            return
        try:
            from webchat import WebChat
        except (ImportError, ValueError):
            self.open_uri(f"http://127.0.0.1:{self.engine.settings.port}/")
            return
        WebChat(self).present()

    # ---------------------------------------------------------------- serve

    def active_settings(self):
        return self.engine.settings if self.engine.state in ("loading", "ready") else self.settings

    def base_url(self):
        return f"http://127.0.0.1:{self.active_settings().port}/v1"

    def model_id(self):
        state = self.engine.state
        model = self.engine.model if state in ("loading", "ready") else self.selected_model()
        return model.name if model else "(none)"

    def server(self):
        """The running server, for the apps that connect to it."""
        s = self.engine.settings
        return Server(s.port, self.engine.model.name, self.engine.context or 8192, s.api_key)

    def on_setting_changed(self, *_):
        s = self.settings
        s.port = int(self.port_row.get_value())
        s.context = int(self.context_row.get_value())
        s.memory_limit = self.limit_row.get_active()
        s.memory_gib = int(self.memory_row.get_value())
        s.threads = int(self.threads_row.get_value())
        s.headroom_gib = int(self.headroom_row.get_value())
        s.prompt_cache = self.cache_row.get_active()
        s.vision = self.vision_row.get_active()
        s.api_key = self.key_row.get_text().strip()
        lan_changed = (s.lan, s.lan_port) != (self.lan_switch.get_active(), int(self.lan_port_row.get_value()))
        s.lan = self.lan_switch.get_active()
        s.lan_port = int(self.lan_port_row.get_value())
        s.save()
        self.memory_row.set_sensitive(s.memory_limit)
        if lan_changed and self.engine.state == "ready":
            # Network serving follows the switch at once, without a reload.
            self.engine.settings.lan, self.engine.settings.lan_port = s.lan, s.lan_port
            threading.Thread(target=self.engine.start_lan if s.lan else self.engine.stop_lan, daemon=True).start()
        self.update_api_rows()
        self.update_banner()

    def show_usage(self):
        """Token use, on the Server page and beside the meters."""
        clients = self.usage.total((1, 7, 30)[self.period.get_selected()])
        rows = [row(name, f"{count(use.requests)} request{'s' * (use.requests != 1)} · {count(use.read)} tokens read"
                          f"{f' ({use.cached / use.read:.0%} from cache)' if use.read else ''}"
                          f" · {count(use.written)} written")
                for name, use in sorted(clients.items(), key=lambda c: -(c[1].read + c[1].written))]
        self.usage_rows.show(rows or [row("Nothing yet", "Each program that asks the model something is listed here")])
        self.readings.show_usage()

    def update_banner(self):
        running = self.engine.state in ("loading", "ready")
        self.banner.set_revealed(running and self.settings.server_key() != self.engine.settings.server_key())

    def update_api_rows(self):
        s = self.active_settings()
        state = self.engine.state
        model_id = self.model_id()
        self.state_row.set_subtitle({
            "ready": "Serving", "loading": "Loading the model…", "stopping": "Stopping…",
            "failed": "The last load failed; see the log below",
        }.get(state, "Not serving: load a model to start the API"))
        self.url_row.set_subtitle(f"http://127.0.0.1:{s.port}/v1")
        self.model_row.set_subtitle(model_id)
        self.lan_row.set_visible(self.settings.lan)
        self.lan_row.set_subtitle(f"http://{lan_address()}:{self.settings.lan_port}/v1")
        auth = f' \\\n  -H "Authorization: Bearer {s.api_key}"' if s.api_key else ""
        key = s.api_key or "not-needed"
        self.example_buffer.set_text(
            f"curl http://127.0.0.1:{s.port}/v1/chat/completions \\\n"
            f'  -H "Content-Type: application/json"{auth} \\\n'
            f"  -d '{{\"model\": \"{model_id}\", \"messages\": [{{\"role\": \"user\", \"content\": \"Hello!\"}}]}}'\n\n"
            "# Python: pip install openai\n"
            "from openai import OpenAI\n"
            f'client = OpenAI(base_url="http://127.0.0.1:{s.port}/v1", api_key="{key}")\n'
            f'reply = client.chat.completions.create(model="{model_id}",\n'
            '    messages=[{"role": "user", "content": "Hello!"}])\n'
            "print(reply.choices[0].message.content)")

    # ---------------------------------------------------------------- log

    def queue_log(self, text):
        with self.log_lock:
            self.pending_log.append(text)

    def flush_log(self):
        with self.log_lock:
            text, self.pending_log = "".join(self.pending_log), []
        if text:
            adjustment = self.log_scroll.get_vadjustment()
            at_end = adjustment.get_value() + adjustment.get_page_size() >= adjustment.get_upper() - 40
            self.log_buffer.insert(self.log_buffer.get_end_iter(), text)
            excess = self.log_buffer.get_char_count() - LOG_LIMIT
            if excess > 0:
                self.log_buffer.delete(self.log_buffer.get_start_iter(), self.log_buffer.get_iter_at_offset(excess))
            if at_end:
                self.log_view.scroll_to_mark(self.log_end, 0, False, 0, 0)
        return True

    # ---------------------------------------------------------------- window

    def toast(self, text, timeout=3):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=timeout))

    def confirm(self, heading, body, action, confirmed, keep="Cancel", destructive=True):
        dialog = Adw.AlertDialog(heading=heading, body=body, default_response="keep", close_response="keep")
        dialog.add_response("keep", keep)
        dialog.add_response("go", action)
        dialog.set_response_appearance("go", Adw.ResponseAppearance.DESTRUCTIVE if destructive
                                       else Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", lambda _, response: confirmed() if response == "go" else None)
        dialog.present(self)

    def copy(self, text):
        self.get_clipboard().set(text)
        self.toast("Copied")

    def copy_button(self, get_text, tooltip="Copy"):
        button = copy_button(get_text, self)
        button.set_tooltip_text(tooltip)
        return button

    def open_uri(self, uri):
        Gtk.UriLauncher.new(uri).launch(self, None, None, None)

    def apply_theme(self):
        scheme = {"light": Adw.ColorScheme.FORCE_LIGHT, "dark": Adw.ColorScheme.FORCE_DARK}
        Adw.StyleManager.get_default().set_color_scheme(scheme.get(self.settings.theme, Adw.ColorScheme.DEFAULT))

    def on_export_log(self):
        path = self.engine.server_log_path()
        if path:
            name = f"inferssd-{self.engine.run_dir.name}-{path.name}"
        else:
            logs = sorted((DATA_DIR / "runs").glob("*.launcher.log"))
            if not logs:
                self.toast("No server has run yet")
                return
            path, name = logs[-1], f"inferssd-{logs[-1].name}"
        dialog = Gtk.FileDialog(title="Export the server log", initial_name=name)

        def chosen(dialog, result):
            try:
                target = dialog.save_finish(result).get_path()
            except GLib.Error:
                return
            try:
                shutil.copyfile(path, target)
                self.toast(f"Saved to {tilde(target)}. Look it over before you share it: it can name your folders",
                           timeout=8)
            except OSError as error:
                self.toast(f"The log could not be saved: {error}", timeout=6)

        dialog.save(self, None, chosen)

    def on_open_run(self):
        folder = self.engine.run_dir or DATA_DIR / "runs"
        if folder.exists():
            Gtk.FileLauncher.new(Gio.File.new_for_path(str(folder))).launch(self, None, None, None)
        else:
            self.toast("No server has run yet")

    def on_about(self):
        about = Adw.AboutDialog(
            application_name="InferSSD Studio", application_icon=APP_ID, version=VERSION, developer_name="hammedrz",
            comments="Chat with and serve mixture-of-experts models whose experts stay on the SSD.\n\n"
                     "An unofficial app, not affiliated with WiCi AI, the authors of InferSSD.",
            website=WEBSITE, issue_url=WEBSITE + "/issues", license_type=Gtk.License.MIT_X11,
            copyright="© 2026 hammedrz")
        about.add_link("inferssd-gemma4 fork", "https://github.com/hammedrz/inferssd-gemma4")
        about.add_link("InferSSD (upstream)", "https://github.com/wici-ai/inferssd")
        about.present(self)

    def close_now(self):
        """Close the window even with a dialog open, which would otherwise take the close request for itself."""
        dialog = self.get_visible_dialog()
        if dialog:
            dialog.force_close()
        self.close()

    def stop_update_and_close(self):
        if self.engine_page.update:
            self.engine_page.on_cancel()
            self.engine_page.update = None
        self.close()

    def on_close_request(self, _window):
        self.downloads.stop_all()
        self.chat_page.stop()
        if self.engine_page.update and not self.closing:
            self.confirm("Stop the engine update?", "The engine is still being built.", "Stop and Close",
                         self.stop_update_and_close, keep="Keep Building")
            return True
        if self.engine.state in ("loading", "ready", "stopping"):
            # Stop the server first; on_engine_state closes the window once it has.
            if not self.closing:
                self.closing = True
                self.toast("Stopping the server…", timeout=0)
                threading.Thread(target=self.engine.stop, daemon=True).start()
            return True
        return False


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.window = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        # The icon beside this file, for runs from a clone without install.sh.
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(str(Path(__file__).resolve().parent))
        Gtk.Window.set_default_icon_name(APP_ID)
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, sig, self.on_signal)

    def do_activate(self):
        if not self.window:
            self.window = Window(self)
        self.window.present()

    def on_signal(self):
        if self.window:
            self.window.close_now()  # stops the server first
        else:
            self.quit()
        return True


if __name__ == "__main__":
    sys.exit(App().run(sys.argv))
