# SPDX-License-Identifier: MIT
"""The Models, Apps, Engine and Preferences pages. Each is a widget that asks the Window for everything else."""

import threading
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk, Pango

import apps
import system
import update
from engine import DATA_DIR, INFERSSD_HOME, model_projector
from hub import CATALOGUE, HUB, HubError, best_projector, fetch_repository, parse_repository
from instruments import Meter, ScaleBar, label


def gigabytes(size):
    return f"{size / 1e12:.2f} TB" if size >= 1e12 else f"{size / 1e9:.1f} GB" if size >= 1e8 else f"{size / 1e6:.0f} MB"


def count(number):
    return f"{number / 1e6:.1f}M" if number >= 1e6 else f"{number / 1e3:.1f}K" if number >= 1e4 else f"{number:,}"


def duration(seconds):
    minutes = int(seconds // 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min" if minutes else "under a minute"


def tilde(path):
    home = str(Path.home())
    return "~" + str(path)[len(home):] if str(path).startswith(home + "/") else str(path)


def button(label="", icon="", tooltip="", style="", clicked=None):
    widget = Gtk.Button(valign=Gtk.Align.CENTER)
    if icon:
        widget.set_icon_name(icon)
    else:
        widget.set_label(label)
    if tooltip:
        widget.set_tooltip_text(tooltip)
        widget.update_property([Gtk.AccessibleProperty.LABEL], [tooltip])
    for name in style.split():
        widget.add_css_class(name)
    if clicked:
        widget.connect("clicked", lambda _: clicked())
    return widget


def tag(text, style=""):
    label = Gtk.Label(label=text, valign=Gtk.Align.CENTER)
    for name in ("caption", "tag", *style.split()):
        label.add_css_class(name)
    return label


def row(title, subtitle="", *suffixes, activated=None, selectable=False):
    """A list row; its texts are plain, not markup."""
    widget = Adw.ActionRow(title=title, subtitle=subtitle, use_markup=False, subtitle_selectable=selectable)
    for suffix in suffixes:
        widget.add_suffix(suffix)
    if activated:
        widget.set_activatable(True)
        widget.connect("activated", lambda _: activated())
    return widget


class Rows:
    """The rows of a preferences group that are rebuilt together."""

    def __init__(self, group):
        self.group, self.rows = group, []

    def show(self, rows):
        for old in self.rows:
            self.group.remove(old)
        self.rows = list(rows)
        for new in self.rows:
            self.group.add(new)


def background(work, done):
    """Run WORK on a thread, then DONE(result, error) on the main loop."""
    def run():
        result = error = None
        try:
            result = work()
        except Exception as problem:  # noqa: BLE001 - every failure is the caller's to show
            error = problem
        GLib.idle_add(lambda: done(result, error) and False)
    threading.Thread(target=run, daemon=True).start()


def bar_row(title, subtitle, bar, *suffixes):
    """A list row with a bar across it, under its texts."""
    texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
    texts.append(label(title, ellipsize=Pango.EllipsizeMode.END, tooltip_text=title))
    texts.append(label(subtitle, "caption quiet", ellipsize=Pango.EllipsizeMode.END))
    line = Gtk.Box(spacing=8)
    line.append(texts)
    for suffix in suffixes:
        line.append(suffix)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=10, margin_bottom=12, margin_start=14,
                  margin_end=10)
    box.append(line)
    bar.set_margin_end(4)
    box.append(bar)
    return Adw.PreferencesRow(child=box, title=title, use_markup=False, activatable=False)


# ==================================================================== Models


class ModelsPage(Adw.Bin):
    FILTERS = ("All models", "On this computer", "To download", "Runs well here")

    def __init__(self, window):
        super().__init__()
        self.window = window
        self.speeds = {}  # (repository, quantization): tokens a second inferssd expects here
        self.speeds_note = ""
        self.progress = {}  # download key: (row, bar)
        page = Adw.PreferencesPage()

        tools = Adw.PreferencesGroup()
        bar = Gtk.Box(spacing=8)
        self.search = Gtk.SearchEntry(placeholder_text="Search models", hexpand=True)
        self.search.connect("search-changed", lambda _: self.show_lists())
        self.filter = Gtk.DropDown.new_from_strings(self.FILTERS)
        self.filter.connect("notify::selected", lambda *_: self.show_lists())
        bar.append(self.search)
        bar.append(self.filter)
        tools.add(bar)
        self.space = Gtk.Label(xalign=0, margin_top=8, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.space.add_css_class("caption")
        self.space.add_css_class("dim-label")
        tools.add(self.space)
        page.add(tools)

        self.download_group = Adw.PreferencesGroup(title="Downloads")
        self.download_rows = Rows(self.download_group)
        self.local_group = Adw.PreferencesGroup(title="On This Computer")
        self.local_group.set_header_suffix(button(icon="folder-new-symbolic", tooltip="Add a folder with models",
                                                  style="flat", clicked=window.on_add_folder))
        self.local_rows = Rows(self.local_group)
        self.shelf_group = Adw.PreferencesGroup(title="Catalogue")
        self.measure = button("Estimate speeds", style="flat", clicked=self.on_measure,
                              tooltip="Measure this computer, and estimate each model's speed on it")
        self.shelf_group.set_header_suffix(self.measure)
        self.shelf_rows = Rows(self.shelf_group)
        other = Adw.PreferencesGroup(title="From Hugging Face", description="Any repository with GGUF files. inferssd "
                                     "runs mixture-of-experts models from the SSD, and others from memory.")
        self.repository = Adw.EntryRow(title="owner/name, or a huggingface.co address", show_apply_button=True)
        self.repository.connect("apply", lambda _: self.on_repository())
        other.add(self.repository)
        for group in (self.download_group, self.local_group, self.shelf_group, other):
            page.add(group)
        self.set_child(page)

    # ---- lists

    def expected(self, repo, label):
        return self.speeds.get((repo, label.lower()))

    def refresh(self):
        self.show_space()
        self.show_downloads()
        self.show_lists()

    def show_space(self):
        folder = Path(self.window.settings.download_dir)
        usage = self.window.free_space(folder)
        text = f"Downloads go to {tilde(folder)}"
        self.space.set_label(f"{text} · {gigabytes(usage.free)} free of {gigabytes(usage.total)}" if usage else text)

    def show_lists(self):
        words = self.search.get_text().lower().split()
        which = self.FILTERS[self.filter.get_selected()]

        def wanted(*texts):
            return all(any(w in t.lower() for t in texts) for w in words)

        local = [m for m in self.window.models if wanted(m.name, m.title, m.architecture)]
        if which in ("To download", "Runs well here"):
            local = []
        self.local_group.set_visible(which in ("All models", "On this computer"))
        largest = max((m.size for m in local), default=0)
        held = system.memory()[1]
        self.local_group.set_description(f"Drawn to scale. The solid part is what this computer's {held / 2**30:.0f} GiB "
                                         "of memory could hold, and the rest stays on the SSD." if local else "")
        self.local_rows.show([self.local_row(m, largest, held) for m in local] or
                             [row("No models here yet", "Download one below, or add a folder that has some")])
        shelf = [m for m in CATALOGUE if wanted(m.name, m.maker, m.repo)] if which != "On this computer" else []
        if which == "To download":
            shelf = [m for m in shelf if not self.downloaded(m)]
        if which == "Runs well here":
            shelf = [m for m in shelf if (self.expected(m.repo, m.suggested) or 0) >= 5]
        self.shelf_group.set_visible(which != "On this computer")
        self.shelf_group.set_description(self.speeds_note)
        empty = ("Estimate speeds first, to see which models reach 5 tokens a second"
                 if which == "Runs well here" and not self.speeds else "Try other words or another filter")
        self.shelf_rows.show([self.shelf_row(m) for m in shelf] or [row("No models match", empty)])

    def downloaded(self, model):
        """The local model that came from this catalogue entry's repository, if any."""
        folder = "/" + model.repo.replace("/", "--") + "/"
        return next((m for m in self.window.models if folder in m.path), None)

    def local_row(self, model, largest, held):
        running = self.window.engine.state in ("loading", "ready") and self.window.engine.model.path == model.path
        facts = [model.quantization] if model.quantization else []
        facts += [gigabytes(model.size), "streams from the SSD" if model.experts else "runs from memory"]
        if model_projector(model.path):
            facts.append("can take images")
        menu = Gio.Menu()
        for label, action in (("Show in Files", "win.show-model"), ("Copy Terminal Command", "win.copy-command"),
                              ("Move to Trash…", "win.trash-model")):
            item = Gio.MenuItem.new(label, None)
            item.set_action_and_target_value(action, GLib.Variant.new_string(model.path))
            menu.append_item(item)
        more = Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=menu, valign=Gtk.Align.CENTER,
                              tooltip_text="More")
        more.add_css_class("flat")
        if running:
            state = self.window.engine.state
            action = button("Eject" if state == "ready" else "Cancel", clicked=self.window.eject)
            mark = tag("Loaded", "success") if state == "ready" else tag("Loading", "accent")
            return bar_row(model.title, " · ".join(facts), ScaleBar(model.size, largest, held), mark, action, more)
        load = button("Load", clicked=lambda: self.window.load_model(model))
        load.set_sensitive(self.window.engine.state != "stopping")
        return bar_row(model.title, " · ".join(facts), ScaleBar(model.size, largest, held), load, more)

    def shelf_row(self, model):
        architectures, dense = self.window.support
        runs = dense if model.dense else model.architecture in architectures
        speed = self.expected(model.repo, model.suggested)
        suffixes = []
        if speed:
            suffixes.append(tag(f"about {speed:.1f} tok/s" if speed < 10 else f"about {speed:.0f} tok/s",
                                "success" if speed >= 5 else "warning" if speed >= 1 else "error"))
        if not runs:
            suffixes.append(tag("Needs a newer inferssd", "warning"))
        elif self.downloaded(model):
            suffixes.append(tag("Downloaded"))
        suffixes.append(Gtk.Image(icon_name="go-next-symbolic"))
        widget = row(model.name, f"{model.maker} · {model.size}\n{model.about}", *suffixes,
                     activated=lambda: ModelDialog(self.window, model.repo, model).present(self.window))
        widget.set_subtitle_lines(3)
        return widget

    # ---- downloads

    def show_downloads(self):
        items = list(self.window.downloads.items)
        self.download_group.set_visible(bool(items))
        self.progress = {}
        self.download_rows.show([self.download_row(d) for d in items])
        self.show_progress()

    def download_row(self, download):
        downloads = self.window.downloads
        bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=130)
        widget = row(download.name, "", bar)
        widget.set_subtitle_lines(3)
        if download.state in ("downloading", "queued"):
            widget.add_suffix(button(icon="media-playback-pause-symbolic", tooltip="Pause", style="flat",
                                     clicked=lambda: downloads.pause(download)))
        elif download.state in ("paused", "failed"):
            widget.add_suffix(button(icon="media-playback-start-symbolic", tooltip="Resume", style="flat",
                                     clicked=lambda: self.on_resume(download)))
        if download.state == "done":
            widget.add_suffix(button(icon="window-close-symbolic", tooltip="Clear from this list", style="flat",
                                     clicked=lambda: downloads.dismiss(download)))
        else:
            widget.add_suffix(button(icon="user-trash-symbolic", tooltip="Cancel this download", style="flat",
                                     clicked=lambda: self.on_cancel(download)))
        self.progress[id(download)] = widget, bar
        return widget

    def show_progress(self):
        """Bring the rows' figures up to date without rebuilding them."""
        for download in list(self.window.downloads.items):
            if id(download) not in self.progress:
                continue
            widget, bar = self.progress[id(download)]
            have, size = download.on_disk(), download.size
            bar.set_fraction(have / size if size else 0)
            part = f"{gigabytes(have)} of {gigabytes(size)}"
            if download.state == "downloading":
                text = download.note or part
                if not download.note and download.speed:
                    text += (f" · {download.speed / 1e6:.1f} MB/s · "
                             f"{duration((size - have) / download.speed)} left")
            else:
                text = {"queued": f"Waiting · {part}", "paused": f"Paused · {part}", "failed": download.error,
                        "done": f"Downloaded · {gigabytes(size)}"}[download.state]
            widget.set_subtitle(f"{download.label} · {text}")

    def on_resume(self, download):
        try:
            self.window.downloads.resume(download)
        except HubError as error:
            self.window.toast(str(error), timeout=8)

    def on_cancel(self, download):
        def confirmed():
            self.window.downloads.cancel(download)
        if download.on_disk() < 50e6:
            confirmed()
            return
        self.window.confirm(f"Cancel {download.name}?", f"The {gigabytes(download.on_disk())} already downloaded will "
                            "be deleted, except files that are complete.", "Cancel Download", confirmed,
                            keep="Keep Downloading")

    # ---- Hugging Face, speeds

    def on_repository(self):
        try:
            repo = parse_repository(self.repository.get_text())
        except HubError as error:
            self.window.toast(str(error), timeout=6)
            return
        known = next((m for m in CATALOGUE if m.repo.lower() == repo.lower()), None)
        ModelDialog(self.window, known.repo if known else repo, known).present(self.window)

    def on_measure(self):
        if self.window.engine.state not in ("stopped", "failed"):
            self.window.toast("Eject the model first: it would slow the measurement")
            return
        self.window.confirm("Estimate speeds on this computer?", "inferssd measures the processor, memory and SSD. It "
                            "takes a few minutes, and keeps the computer busy. If your model folder has no file of "
                            "1 GB or more, it writes a 4 GB test file there and removes it.", "Measure",
                            lambda: self.load_speeds(measure=True), destructive=False)

    def load_speeds(self, measure=False):
        """Ask inferssd what it expects of the catalogue here; without MEASURE, only from an existing profile."""
        installation = self.window.installation()
        models = sorted(self.window.models, key=lambda m: -m.size)
        folder = Path(self.window.settings.download_dir)
        # A model file stands for its drive; without one, measuring would write a test file.
        drive = models[0].path if models else folder if measure else None
        if not installation or installation.python is None or not drive:
            if measure:
                self.window.toast("inferssd was not found: see the Engine page")
            return
        if measure:
            folder.mkdir(parents=True, exist_ok=True)
            self.measure.set_sensitive(False)
            self.speeds_note = "Measuring this computer…"
            self.show_lists()

        def done(speeds, error):
            self.measure.set_sensitive(True)
            self.speeds = speeds or self.speeds
            self.speeds_note = "Speeds are inferssd's estimates for this computer, not measurements." if self.speeds else ""
            if self.speeds:
                self.measure.set_label("Measure again")
            if error and measure:
                self.window.toast(f"The speeds could not be estimated: {error}", timeout=8)
            self.show_lists()
            self.window.engine_page.show_machine()

        background(lambda: system.speed_estimates(installation, drive, measure), done)


class ModelDialog(Adw.Dialog):
    """A repository's quantizations, to download one."""

    def __init__(self, window, repo, model=None):
        super().__init__(title=model.name if model else repo.split("/")[1], content_width=620, content_height=640)
        self.window, self.repo, self.model = window, repo, model
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        self.stack = Gtk.Stack()
        self.stack.add_named(Adw.StatusPage(title="Reading the file list…", child=Adw.Spinner(
            width_request=32, height_request=32)), "busy")
        self.failed = Adw.StatusPage(icon_name="dialog-warning-symbolic", title="Could not list the files",
                                     child=button("Try Again", style="pill", clicked=self.fetch))
        self.failed.get_child().set_halign(Gtk.Align.CENTER)
        self.stack.add_named(self.failed, "failed")
        view.set_content(self.stack)
        self.set_child(view)
        self.fetch()

    def fetch(self):
        self.stack.set_visible_child_name("busy")
        token = self.window.hub_token
        background(lambda: fetch_repository(self.repo, token), self.on_fetched)

    def on_fetched(self, repository, error):
        if error:
            self.failed.set_description(GLib.markup_escape_text(str(error)))
            self.stack.set_visible_child_name("failed")
            return
        self.repository = repository
        page = Adw.PreferencesPage()
        page.add(self.facts())
        architectures, dense = self.window.support
        known = repository.architecture in architectures
        if repository.architecture and not known and not (dense and "embedding" not in repository.architecture):
            note = Adw.PreferencesGroup()
            note.add(row("This model may not run", f"Your inferssd does not list the {repository.architecture} "
                         "architecture. A newer one may.", Gtk.Image(icon_name="dialog-warning-symbolic")))
            page.add(note)
        self.projector = best_projector([p.path for p in repository.projectors])
        files = Adw.PreferencesGroup(title="Quantizations", description="Smaller files are quicker and less exact. Drawn "
                                     "to scale: the solid part is what this computer's memory could hold.")
        if self.projector:
            size = next(p.size for p in repository.projectors if p.path == self.projector)
            self.images = Adw.SwitchRow(title="Include image input",
                                        subtitle=f"Adds a {gigabytes(size)} file, and uses that much more memory")
            self.images.set_active(self.window.settings.vision)
            options = Adw.PreferencesGroup()
            options.add(self.images)
            page.add(options)
        suggested = self.model.suggested.lower() if self.model else ""
        variants = sorted(repository.variants, key=lambda v: v.label.lower() != suggested)
        for variant in variants:
            files.add(self.variant_row(variant, variant.label.lower() == suggested))
        page.add(files)
        self.stack.add_named(page, "files")
        self.stack.set_visible_child_name("files")

    def facts(self):
        group = Adw.PreferencesGroup()
        if self.model:
            group.set_description(self.model.about)
            memory = system.memory()[1]
            rows = [row("Parameters", self.model.size), row("Kept in memory", f"About {self.model.memory_gb:.1f} GB of "
                    f"weights are needed for every token; this computer has {memory / 1e9:.0f} GB")]
            if speed := self.window.models_page.expected(self.repo, self.model.suggested):
                rows.append(row("Expected speed here", f"About {speed:.1f} tokens a second with {self.model.suggested}, "
                                "by inferssd's estimate"))
            for item in rows:
                item.add_css_class("property")
                group.add(item)
        group.add(row("Repository", self.repo, Gtk.Image(icon_name="adw-external-link-symbolic"),
                      activated=lambda: self.window.open_uri(f"{HUB}/{self.repo}")))
        return group

    def variant_row(self, variant, suggested):
        count_ = len(variant.files)
        target = Path(self.window.settings.download_dir) / self.repo.replace("/", "--")
        whole = all((target / f.path).is_file() and (target / f.path).stat().st_size == f.size for f in variant.files)
        listed = self.window.downloads.find(self.repo, variant.files[0].path)
        text = gigabytes(variant.size) + (f" in {count_} files" if count_ > 1 else "")
        if whole:
            action = tag("Downloaded")
        elif listed:
            action = tag({"downloading": "Downloading", "queued": "Waiting"}.get(listed.state, "Paused"))
        else:
            action = button("Download", style="suggested-action" if suggested else "",
                            clicked=lambda: self.on_download(variant))
        largest = max(v.size for v in self.repository.variants)
        return bar_row(variant.label, text, ScaleBar(variant.size, largest, system.memory()[1]),
                       *([tag("Suggested", "accent")] if suggested else []), action)

    def on_download(self, variant):
        name = self.model.name if self.model else self.repo.split("/")[1].removesuffix("-GGUF")
        projector = None
        if self.projector and self.images.get_active():
            projector = next(p for p in self.repository.projectors if p.path == self.projector)
        try:
            self.window.start_download(self.repository, variant, name, projector)
        except (HubError, OSError) as error:
            alert = Adw.AlertDialog(heading="Cannot download this", body=str(error))
            alert.add_response("ok", "OK")
            alert.present(self)
            return
        self.close()


# ==================================================================== Apps


class AppsPage(Adw.Bin):
    def __init__(self, window):
        super().__init__()
        self.window = window
        page = Adw.PreferencesPage()
        self.note = Adw.PreferencesGroup()
        self.note_row = row("", "", Gtk.Image(icon_name="dialog-information-symbolic"))
        self.note_row.set_subtitle_lines(4)
        self.note.add(self.note_row)
        page.add(self.note)
        self.installed = Adw.PreferencesGroup(title="On This Computer", description="Open starts the app in a "
                                              "terminal with the local model, for that session only. The app's own "
                                              "settings and account are not changed.")
        self.installed.set_header_suffix(button(icon="view-refresh-symbolic", tooltip="Look for apps again",
                                                style="flat", clicked=self.refresh))
        self.installed_rows = Rows(self.installed)
        page.add(self.installed)
        self.others = Adw.PreferencesGroup(title="Also Works With", description="Install one and it shows up above.")
        self.other_rows = Rows(self.others)
        page.add(self.others)
        api = Adw.PreferencesGroup(title="Any Other App", description="Apps that speak the OpenAI or Anthropic API can "
                                   "use the loaded model with these.")
        self.api_rows = {}
        for name, get in (("OpenAI base URL", window.base_url),
                          ("Anthropic base URL", lambda: window.base_url().removesuffix("/v1")),
                          ("Model", window.model_id), ("API key", lambda: window.active_settings().api_key)):
            widget = row(name, "", window.copy_button(get, f"Copy the {name}"), selectable=True)
            widget.add_css_class("property")
            self.api_rows[name] = widget, get
            api.add(widget)
        page.add(api)
        self.set_child(page)

    def app_row(self, app):
        ready = self.window.engine.state == "ready"
        start = button("Open", clicked=lambda: self.on_open(app))
        start.set_sensitive(ready)
        copy = button(icon="edit-copy-symbolic", tooltip="Copy the terminal command", style="flat",
                      clicked=lambda: self.on_copy(app))
        copy.set_sensitive(ready)
        return row(app.name, f"{app.about} · {tilde(app.path())}", copy, start)

    def refresh(self):
        engine = self.window.engine
        found = [a for a in apps.APPS if a.path()]
        missing = [a for a in apps.APPS if not a.path()]
        self.installed_rows.show([self.app_row(a) for a in found] or
                                 [row("No supported apps found", "Install one of those below")])
        self.others.set_visible(bool(missing))
        self.other_rows.show([row(a.name, a.about, Gtk.Image(icon_name="adw-external-link-symbolic"),
                                  activated=lambda a=a: self.window.open_uri(a.site)) for a in missing])
        for widget, get in self.api_rows.values():
            text = get()
            widget.set_subtitle(text or "None: any text will do")
        small = engine.state == "ready" and 0 < engine.context < apps.AGENT_CONTEXT
        self.note.set_visible(engine.state != "ready" or small)
        if small:
            self.note_row.set_title("This context is small for coding agents")
            self.note_row.set_subtitle(
                f"The model keeps {engine.context:,} tokens, and an agent such as Claude Code or Codex sends about "
                f"15,000 before your first message. Set the context length on the Server page to {apps.AGENT_CONTEXT:,} "
                "or more, and reload.")
        else:
            self.note_row.set_title("Load a model first")
            self.note_row.set_subtitle("The apps use the model that is loaded.")

    def on_copy(self, app):
        self.window.copy(apps.shell_command(app, self.window.server()))

    def on_open(self, app):
        dialog = Gtk.FileDialog(title=f"Choose the folder {app.name} works in", accept_label="Open Here")
        last = self.window.settings.work_dir
        if last and Path(last).is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(last))

        def chosen(dialog, result):
            try:
                folder = dialog.select_folder_finish(result).get_path()
            except GLib.Error:
                return
            if not folder:
                return
            self.window.settings.work_dir = folder
            self.window.settings.save()
            if self.window.engine.state != "ready":
                self.window.toast("The model is no longer loaded")
                return
            try:
                apps.open_app(app, self.window.server(), folder, DATA_DIR / "launch")
            except OSError as error:
                self.window.toast(f"{app.name} could not be opened: {error}", timeout=6)

        dialog.select_folder(self.window, None, chosen)


# ==================================================================== Engine


class EnginePage(Adw.Bin):
    """The inferssd in use: its version, updating it, where it is, and what it measured of this computer."""

    def __init__(self, window):
        super().__init__()
        self.window = window
        self.status = self.update = None
        self.checking = False
        page = Adw.PreferencesPage()

        self.group = Adw.PreferencesGroup(title="Update inferssd", description="inferssd is the engine that runs the "
                                          "models. Studio is a window around it, and the two update separately.")
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        card.add_css_class("card")
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_top=18, margin_bottom=18,
                        margin_start=18, margin_end=18)
        card.append(inner)
        line = Gtk.Box(spacing=12)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        self.version = label("", "title-2 mono")
        self.kind = label("", "caption quiet", wrap=True)
        texts.append(self.version)
        texts.append(self.kind)
        self.check = button("Check for updates", clicked=self.on_check)
        line.append(texts)
        line.append(self.check)
        inner.append(line)
        self.finding = label("", wrap=True, visible=False)
        inner.append(self.finding)
        self.actions = Adw.WrapBox(child_spacing=8, line_spacing=8, visible=False)
        self.go = button("", style="suggested-action", clicked=self.on_update)
        self.release = button("Install the release instead", clicked=lambda: self.on_update(release=True))
        self.page_link = button("Release page", style="flat", clicked=lambda: window.open_uri(self.status.page))
        for child in (self.go, self.release, self.page_link):
            self.actions.append(child)
        inner.append(self.actions)
        self.running = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, visible=False)
        head = Gtk.Box(spacing=8)
        self.step = label("", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.stop = button("Cancel", clicked=self.on_cancel)
        head.append(Adw.Spinner(width_request=16, height_request=16))
        head.append(self.step)
        head.append(self.stop)
        self.meter = Meter(48)
        self.running.append(head)
        self.running.append(self.meter)
        inner.append(self.running)
        self.output = Gtk.TextBuffer()
        self.output_end = self.output.create_mark("end", self.output.get_end_iter(), False)
        view = Gtk.TextView(buffer=self.output, editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.CHAR)
        view.add_css_class("log-view")
        self.output_scroll = Gtk.ScrolledWindow(child=view, height_request=200)
        self.details = Gtk.Expander(label="Output", child=self.output_scroll, visible=False)
        inner.append(self.details)
        self.group.add(card)
        page.add(self.group)

        self.news = Adw.PreferencesGroup(title="What Is New", visible=False)
        self.news_rows = Rows(self.news)
        page.add(self.news)

        place = Adw.PreferencesGroup(title="Installation")
        self.location = row("Location", "", button(icon="edit-undo-symbolic", tooltip="Find it automatically",
                                                   style="flat", clicked=lambda: window.set_inferssd("")),
                            button("Choose…", clicked=window.on_choose_inferssd), selectable=True)
        place.add(self.location)
        auto = Adw.SwitchRow(title="Check for updates at start", active=window.settings.check_updates,
                             subtitle="Asks GitHub each time Studio opens; nothing is installed until you say so")
        auto.connect("notify::active", lambda r, _: window.set_setting("check_updates", r.get_active()))
        place.add(auto)
        page.add(place)

        self.machine = Adw.PreferencesGroup(title="This Computer", description="What inferssd measured, and plans "
                                            "each load with.")
        self.machine.set_header_suffix(button("Measure at next load", style="flat", clicked=self.on_measure))
        self.machine_rows = Rows(self.machine)
        page.add(self.machine)
        self.set_child(page)
        self.show_machine()

    def refresh(self):
        found = self.window.installation()
        self.location.set_subtitle(tilde(found.root) if found else "Not found: install inferssd, or choose its folder")
        self.version.set_label((found.version() or "Unknown version") if found else "Not installed")
        if found:
            backends = found.gpu_backends()
            hardware = "" if backends is None else f" · built for {', '.join(backends) or 'the processor only'}"
            self.kind.set_label(("Installed by its installer" if found.released() else "A source checkout") + hardware)
        else:
            self.kind.set_label("Studio needs it to run models.")
        busy = bool(self.update)
        self.running.set_visible(busy)
        self.check.set_visible(bool(found) and not busy)
        self.check.set_sensitive(not self.checking)
        self.check.set_label("Checking…" if self.checking else "Check for updates")
        self.show_status(found)

    def show_status(self, found):
        """What the last check found, and the buttons that act on it."""
        status, busy = self.status, bool(self.update)
        self.finding.set_visible(bool(status) and not busy)
        self.actions.set_visible((bool(status) or not found) and not busy)
        self.release.set_visible(False)
        self.page_link.set_visible(bool(status and status.page))
        self.go.set_visible(True)
        if not found:
            self.go.set_label("Install inferssd")
            self.news.set_visible(False)
            return
        if not status:
            self.news.set_visible(False)
            return
        if status.released:
            newer = status.release_newer()
            self.finding.set_label(f"Release {status.latest} of {status.published} is available." if newer else
                                   f"You have the latest release, {status.latest}.")
            self.go.set_label(f"Update to {status.latest}")
            self.go.set_visible(newer)
        else:
            commits, name = len(status.commits), status.upstream
            if not name:
                text = "This checkout's branch follows no other one, so Studio cannot tell what is new for it."
            elif status.ahead and commits:
                text = (f"This branch has {status.ahead} commits of its own and lacks {commits} from {name}. "
                        "Bring them together with git first.")
            elif commits:
                text = f"{name} is {commits}{'+' if commits == 300 else ''} commit{'s' * (commits != 1)} ahead of yours."
            elif status.unbuilt:
                text = "The source is newer than the engine built from it. Build it to use it."
            else:
                text = f"Up to date with {name}."
            if status.edited and commits:
                text += (f" You edited {len(status.edited)} file{'s' * (len(status.edited) != 1)} here "
                         f"({', '.join(Path(e).name for e in status.edited[:3])}"
                         f"{'…' if len(status.edited) > 3 else ''}). Your edits are kept: if the update would touch the "
                         "same files, it stops before it changes anything.")
            newer = status.release_newer()
            text += f"\nThe latest release is {status.latest}, {'newer' if newer else 'not newer'} than yours."
            self.finding.set_label(text)
            self.go.set_visible(status.available() and not (status.ahead and commits))
            self.go.set_label("Update and build" if commits else "Build")
            self.release.set_visible(newer)
        self.show_news(status)

    def show_news(self, status):
        if status.released and status.release_newer() and status.notes.strip():
            from chatview import Markdown  # it builds on this module
            notes = Markdown(self.window.copy)
            notes.set_text(status.notes)
            self.news_rows.show([notes])
            self.news.set_visible(True)
        elif status.commits:
            shown = [row(subject, commit) for commit, subject in status.commits[:40]]
            if len(status.commits) > 40:
                shown.append(row(f"And {len(status.commits) - 40} more"))
            self.news_rows.show(shown)
            self.news.set_visible(True)
        else:
            self.news.set_visible(False)

    def on_check(self, quiet=False):
        """Look for an update; QUIET, at start, says nothing when it fails."""
        if self.checking or self.update:
            return
        found = self.window.installation()
        self.checking = True
        self.refresh()

        def done(status, error):
            self.checking = False
            if error and not quiet:
                self.window.toast(f"The check failed: {error}", timeout=6)
            elif not error:
                self.status = status
                self.window.set_update_mark(status.available())
            self.refresh()

        background(lambda: update.check(found), done)

    def on_update(self, release=False):
        window, found = self.window, self.window.installation()
        checkout = bool(found) and not found.released() and not release
        missing = update.missing_tools()
        if missing:
            window.toast(f"The build needs tools this computer lacks. Install them with: sudo apt install "
                         f"{' '.join(missing)}", timeout=12)
            return
        if checkout and window.engine.state not in ("stopped", "failed"):
            window.toast("Eject the model first: the update replaces the engine that runs it")
            return
        try:
            script = update.checkout_script(found) if checkout else update.release_script(INFERSSD_HOME)
        except ValueError as error:
            window.toast(f"This checkout cannot be updated from here: {error}", timeout=8)
            return
        if checkout:
            title, body = "Update this checkout?", (
                f"Studio moves {tilde(found.root)} forward with git, builds the engine and installs its framework. It "
                "takes several minutes and keeps the processor busy. Models cannot be loaded until it is done.")
        else:
            title, body = ("Update inferssd?" if found and found.released() else "Install inferssd's release?"), (
                "Studio downloads WiCi AI's installer from GitHub and runs it. It builds the latest release for this "
                f"computer in {tilde(INFERSSD_HOME)}, which takes several minutes. The engine you have now stays until "
                "the new one is ready.")
        action = "Build" if checkout and not self.status.commits else "Update" if found else "Install"
        window.confirm(title, body, action, lambda: self.run(script, checkout), destructive=False)

    def run(self, script, checkout):
        self.output.set_text("")
        self.details.set_visible(True)
        self.lines, self.drawing = [], False
        try:
            self.update = update.Update(script, self.on_text, lambda code: GLib.idle_add(self.on_done, code, checkout))
        except OSError as error:
            self.window.toast(str(error))
            return
        self.stop.set_sensitive(True)
        self.stop.set_label("Cancel")
        self.show_output()
        self.refresh()
        self.window.on_update_running(True, checkout)

    def on_text(self, text):
        """From the update's thread; the page shows what came a few times a second."""
        self.lines.append(text)
        if not self.drawing:
            self.drawing = True
            GLib.timeout_add(200, self.show_output)

    def show_output(self):
        self.drawing = False
        lines, self.lines = self.lines, []
        end = self.output_scroll.get_vadjustment()
        at_end = end.get_value() + end.get_page_size() >= end.get_upper() - 40
        self.output.insert(self.output.get_end_iter(), "".join(lines))
        if at_end:
            view = self.output_scroll.get_child()
            view.scroll_to_mark(self.output_end, 0, False, 0, 0)
        if self.update:
            step, fraction = self.update.step, self.update.fraction
            self.step.set_label(step + (f" · {fraction:.0%}" if fraction is not None else "…"))
            self.meter.set(fraction or 0)
        return False

    def on_cancel(self):
        self.stop.set_sensitive(False)
        self.stop.set_label("Stopping…")
        self.update.cancel()

    def on_done(self, code, checkout):
        if not self.update:
            return False  # the window is closing
        self.show_output()
        cancelled, self.update = self.update.cancelled, None
        self.window.on_update_running(False, checkout)
        if code == 0:
            self.status = None
            self.window.set_update_mark(False)
            if not checkout:
                self.window.set_inferssd("")  # the installer's own place, also when a checkout was in use
            self.window.refresh_models()
            found = self.window.installation()
            self.window.toast(f"inferssd {found.version() if found else ''} is ready")
        elif cancelled:
            self.window.toast("The update was cancelled")
        else:
            self.details.set_expanded(True)
            self.window.toast("The update did not finish; its output says why", timeout=6)
        self.refresh()
        if code:
            self.on_check(quiet=True)
        return False

    def show_machine(self):
        data = system.machine()
        rows = []
        hard = (data.get("identity") or {}).get("hard") or {}
        if hard.get("cpu_brand"):
            rows.append(row("Processor", f"{hard['cpu_brand']} · {hard.get('logical_cpus', '?')} threads"))
        reads = [r.get("Bps", 0) for r in (data.get("memory") or {}).get("dram_read_Bps") or []]
        if hard.get("ram_bytes"):
            speed = f" · {max(reads) / 1e9:.0f} GB/s read" if reads else ""
            rows.append(row("Memory", f"{hard['ram_bytes'] / 2**30:.0f} GiB{speed}"))
        for drive, speed in system.drives(data):
            rows.append(row("Storage", f"{drive} · {speed / 1e9:.1f} GB/s read"))
        for item in rows:
            item.add_css_class("property")
        self.machine_rows.show(rows or [row("Not measured yet", "inferssd measures the machine on the first load")])

    def on_measure(self):
        self.window.engine.reprofile = True
        self.window.toast("The computer will be measured when a model is next loaded; that load takes a few "
                          "minutes longer", timeout=6)


# ==================================================================== Preferences


class PreferencesDialog(Adw.PreferencesDialog):
    THEMES = (("system", "Follow the system"), ("light", "Light"), ("dark", "Dark"))

    def __init__(self, window):
        super().__init__(title="Preferences", content_height=680)
        self.window = window
        settings = window.settings
        page = Adw.PreferencesPage()

        general = Adw.PreferencesGroup(title="General")
        autoload = Adw.SwitchRow(title="Load the last model at start", active=settings.autoload)
        autoload.connect("notify::active", lambda r, _: window.set_setting("autoload", r.get_active()))
        theme = Adw.ComboRow(title="Appearance", model=Gtk.StringList.new([t[1] for t in self.THEMES]))
        theme.set_selected(next((i for i, t in enumerate(self.THEMES) if t[0] == settings.theme), 0))
        theme.connect("notify::selected", lambda r, _: self.on_theme(self.THEMES[r.get_selected()][0]))
        drive_map = Adw.SwitchRow(title="Drive map", active=settings.drive_map, subtitle="The engine writes down what "
                                  "each layer uses, up to a few hundred MB an hour while it answers, in its run folder. "
                                  "Applies at the next load")
        drive_map.connect("notify::active", lambda r, _: window.set_setting("drive_map", r.get_active()))
        for widget in (autoload, theme, drive_map):
            general.add(widget)
        page.add(general)

        chat = Adw.PreferencesGroup(title="Instructions", description="What the model is told at the start of every "
                                    "chat, such as how to answer or what language to use.")
        self.instructions = Gtk.TextBuffer(text=settings.instructions)
        self.instructions.connect("changed", lambda b: window.set_setting("instructions", b.get_property("text")))
        view = Gtk.TextView(buffer=self.instructions, wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=10, bottom_margin=10,
                            left_margin=12, right_margin=12, accepts_tab=False)
        view.update_property([Gtk.AccessibleProperty.LABEL], ["Instructions"])
        scroll = Gtk.ScrolledWindow(child=view, height_request=96, overflow=Gtk.Overflow.HIDDEN)
        scroll.add_css_class("card")
        chat.add(scroll)
        page.add(chat)

        storage = Adw.PreferencesGroup(title="Models")
        self.folder_row = row("Download folder", "", button("Choose…", clicked=self.on_download_folder))
        storage.add(self.folder_row)
        self.folders = Adw.ExpanderRow(title="Folders searched for models")
        self.folders.add_suffix(button("Add…", clicked=window.on_add_folder))
        self.folder_rows = []
        storage.add(self.folders)
        token = Adw.PasswordEntryRow(title="Hugging Face access token (optional)", show_apply_button=False,
                                     text=window.hub_token)
        token.set_show_apply_button(True)
        token.connect("apply", lambda r: window.save_token(r.get_text().strip()))
        storage.add(token)
        page.add(storage)

        logs = Adw.PreferencesGroup(title="Logs", description="Logs, chats and token counts stay on this computer.")
        logs.add(row("Export the server log", "Saves the last run's log, for a bug report",
                     button("Export…", clicked=window.on_export_log)))
        logs.add(row("Run folders", tilde(DATA_DIR / "runs"), button("Open", clicked=window.on_open_run)))
        page.add(logs)
        self.add(page)
        self.refresh()

    def on_theme(self, theme):
        self.window.set_setting("theme", theme)
        self.window.apply_theme()

    def refresh(self):
        settings = self.window.settings
        self.folder_row.set_subtitle(tilde(settings.download_dir))
        for old in self.folder_rows:
            self.folders.remove(old)
        self.folder_rows = [row(tilde(d), "", button(icon="list-remove-symbolic", tooltip="Stop searching this folder",
                                                     style="flat", clicked=lambda d=d: self.on_remove_folder(d)))
                            for d in settings.model_dirs]
        for new in self.folder_rows:
            self.folders.add_row(new)
        self.folders.set_subtitle(f"{len(settings.model_dirs)} folder{'s' * (len(settings.model_dirs) != 1)}")

    def on_remove_folder(self, folder):
        self.window.settings.model_dirs.remove(folder)
        self.window.settings.save()
        self.refresh()
        self.window.refresh_models()

    def on_download_folder(self):
        self.window.choose_folder("Choose where models are downloaded", self.window.set_download_dir)
