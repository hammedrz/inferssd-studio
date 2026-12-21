# SPDX-License-Identifier: MIT
"""The Chat page: one conversation, its answers as they are written, and the message box."""

import base64

from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango

from chat import Answer, Chat
from markdown import parse
from instruments import Thumbnail, label
from pages import button, count

IMAGE_SIDE = 1536  # pixels; a larger image is made smaller before it is sent
REDRAW = 70  # milliseconds between updates of an answer being written


def image_url(pixbuf):
    """A picture as the data address the API takes, no larger than a model makes use of."""
    width, height = pixbuf.get_width(), pixbuf.get_height()
    shrink = min(1, IMAGE_SIDE / max(width, height))
    if shrink < 1:
        pixbuf = pixbuf.scale_simple(max(1, int(width * shrink)), max(1, int(height * shrink)),
                                     GdkPixbuf.InterpType.BILINEAR)
    kind, options = ("png", {}) if pixbuf.get_has_alpha() else ("jpeg", {"quality": "90"})
    data = pixbuf.save_to_bufferv(kind, list(options), list(options.values()))[1]
    return f"data:image/{kind};base64,{base64.b64encode(data).decode()}"


def picture(url, side):
    """An image message's picture, or None when it cannot be read."""
    try:
        texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(base64.b64decode(url.split(",", 1)[1])))
    except (GLib.Error, ValueError, IndexError):
        return None
    return Thumbnail(texture, side)


class Markdown(Gtk.Box):
    """Rendered Markdown. A new text changes only the blocks that differ, so an answer can grow in place."""

    def __init__(self, copy):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("prose")
        self.copy, self.blocks, self.widgets = copy, [], []

    def set_text(self, text):
        blocks = parse(text)
        same = 0
        while same < min(len(blocks), len(self.blocks)) and blocks[same] == self.blocks[same]:
            same += 1
        for i in range(same, len(blocks)):
            old, new = self.blocks[i] if i < len(self.blocks) else None, blocks[i]
            if old and old.kind == new.kind and (old.level, old.mark) == (new.level, new.mark) and new.kind != "table":
                self.widgets[i].fill(new)
                continue
            for widget in self.widgets[i:]:
                self.remove(widget)
            del self.widgets[i:], self.blocks[i:]
            widget = self.build(new, blocks[i - 1] if i else None)
            self.widgets.append(widget)
            self.append(widget)
        for widget in self.widgets[len(blocks):]:
            self.remove(widget)
        del self.widgets[len(blocks):]
        self.blocks = blocks

    def text(self, block, *styles):
        widget = label("", " ".join(styles), wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True,
                       hexpand=True, yalign=0)
        widget.connect("activate-link", self.on_link)
        widget.set_markup(block.text)
        return widget

    def on_link(self, widget, uri):
        Gtk.UriLauncher.new(uri).launch(widget.get_root(), None, None, None)
        return True

    def build(self, block, before):
        space = 0 if not before else 5 if block.kind == before.kind == "item" else 20 if block.kind == "heading" else 12
        if block.kind == "code":
            box = self.code(block)
        elif block.kind == "table":
            box = self.table(block)
        elif block.kind == "rule":
            box = Gtk.Separator()
            box.fill = lambda _: None
        elif block.kind == "item":
            box = Gtk.Box(spacing=10, margin_start=4 + 22 * block.level)
            box.append(label(block.mark, "quiet", valign=Gtk.Align.START, width_chars=2, xalign=1))
            text = self.text(block)
            box.append(text)
            box.fill = lambda new: text.set_markup(new.text)
        else:
            box = self.text(block, *{"heading": [f"h{min(block.level, 3)}"], "quote": ["quoted"]}.get(block.kind, []))
            box.fill = lambda new, text=box: text.set_markup(new.text)
        box.set_margin_top(space)
        return box

    def code(self, block):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.add_css_class("code")
        text = label("", selectable=True, yalign=0, margin_start=16, margin_end=16, margin_bottom=14)
        text.set_text(block.text)
        head = Gtk.Box(margin_start=16, margin_end=6, margin_top=4)
        head.append(label(block.mark or "text", "caption quiet", hexpand=True))
        head.append(button(icon="edit-copy-symbolic", tooltip="Copy the code", style="flat circular quiet",
                           clicked=lambda: self.copy(text.get_text())))
        box.append(head)
        box.append(Gtk.ScrolledWindow(child=text, vscrollbar_policy=Gtk.PolicyType.NEVER))
        box.fill = lambda new: text.set_text(new.text)
        return box

    def table(self, block):
        grid = Gtk.Grid()
        for y, row in enumerate(block.rows):
            for x, cell in enumerate(row):
                # A long cell wraps at a fixed width: one free to shrink would make the table reserve its tallest.
                long = len(cell) > 48
                widget = label("", "cell first" if not y else "cell", selectable=True, yalign=0, wrap=long,
                               width_chars=42 if long else -1, max_width_chars=42 if long else -1)
                widget.connect("activate-link", self.on_link)
                widget.set_markup(cell)
                grid.attach(widget, x, y, 1, 1)
        return Gtk.ScrolledWindow(child=grid, vscrollbar_policy=Gtk.PolicyType.NEVER)


class Question(Gtk.Box):
    def __init__(self, page, message):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4, halign=Gtk.Align.END)
        bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, halign=Gtk.Align.END)
        bubble.add_css_class("question")
        for url in message.get("images") or []:
            if shown := picture(url, 260):
                bubble.append(shown)
        if message["content"]:
            bubble.append(label(message["content"], "prose", wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                selectable=True, max_width_chars=60))
        self.append(bubble)
        tools = Gtk.Box(halign=Gtk.Align.END)
        tools.append(button(icon="edit-copy-symbolic", tooltip="Copy", style="flat circular quiet",
                            clicked=lambda: page.window.copy(message["content"])))
        tools.append(button(icon="document-edit-symbolic", tooltip="Edit and ask again", style="flat circular quiet",
                            clicked=lambda: page.edit(message)))
        self.append(tools)


class Reply(Gtk.Box):
    """An answer: from the conversation, or an Answer still being written."""

    def __init__(self, page):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.page = page
        self.thinking = label("", "quiet", wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True,
                              margin_start=24, margin_top=6)
        self.expander = Gtk.Expander(child=self.thinking, visible=False)
        self.append(self.expander)
        self.body = Markdown(page.window.copy)
        self.append(self.body)
        self.wait = Gtk.Box(spacing=10, visible=False)
        self.wait.append(Adw.Spinner(width_request=18, height_request=18))
        self.wait_text = label("", "quiet")
        self.wait.append(self.wait_text)
        self.append(self.wait)
        self.problem = label("", "error", wrap=True, visible=False, selectable=True)
        self.append(self.problem)
        self.tools = Gtk.Box(visible=False)
        self.copy = button(icon="edit-copy-symbolic", tooltip="Copy the answer", style="flat circular quiet",
                           clicked=lambda: page.window.copy(self.text))
        self.again = button(icon="view-refresh-symbolic", tooltip="Answer again", style="flat circular quiet",
                            clicked=page.regenerate)
        self.figures = label("", "caption mono quiet", margin_start=8, ellipsize=Pango.EllipsizeMode.END)
        for child in (self.copy, self.again, self.figures):
            self.tools.append(child)
        self.append(self.tools)
        self.text = ""

    def show_thinking(self, text, title):
        self.expander.set_visible(bool(text))
        self.expander.set_label(title)
        if self.expander.get_expanded() or not self.thinking.get_text():
            self.thinking.set_text(text)

    def follow(self, answer):
        """Show ANSWER as far as it has come."""
        self.text = answer.text
        self.show_thinking(answer.thinking, "Thoughts" if answer.text else f"Thinking · {answer.tokens} tokens")
        self.body.set_text(answer.text)
        self.wait.set_visible(not answer.text and not answer.thinking)
        if answer.prompt_tokens and answer.progress < 1:
            self.wait_text.set_label(f"Reading {count(answer.prompt_tokens)} tokens · {answer.progress:.0%}")
        else:
            self.wait_text.set_label("Reading your message" if not answer.prompt_tokens else "Starting to answer")

    def finish(self, message, last):
        """Show a whole answer; LAST is the conversation's end, which can be answered again."""
        self.text = message["content"]
        self.wait.set_visible(False)
        thought = message.get("thought")
        thinking = message.get("thinking", "")
        self.show_thinking(thinking, f"Thought for {thought:.0f} s" if thought else "Thoughts")
        self.thinking.set_text(thinking)
        self.body.set_text(self.text)
        problem = message.get("error") or ("The answer reached the end of the context. Start a new chat, or set a "
                                           "longer context on the Server page." if message.get("cut") else "")
        self.problem.set_label(problem)
        self.problem.set_visible(bool(problem))
        facts = [f"{message['speed']:.1f} tok/s" if message.get("speed") else "",
                 f"{message['tokens']:,} tokens" if message.get("tokens") else "",
                 "stopped" if message.get("stopped") else "", message.get("model", "")]
        self.figures.set_label(" · ".join(filter(None, facts)))
        self.copy.set_visible(bool(self.text))
        self.again.set_visible(last)
        self.tools.set_visible(True)


class ChatPage(Gtk.Box):
    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.chat = Chat()
        self.answer = None  # the Answer being written, and where it goes
        self.answering = self.reply = None
        self.update_waiting = False
        self.editing = None  # the message a new one will replace
        self.images = []
        self.stick = True  # keep the end in view as the answer grows

        self.stack = Gtk.Stack(vexpand=True)
        self.stack.add_named(self.build_empty(), "empty")
        self.messages = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22, margin_top=26, margin_bottom=20,
                                margin_start=24, margin_end=24)
        viewport = Gtk.Viewport(child=Adw.Clamp(child=self.messages, maximum_size=780), scroll_to_focus=False)
        self.scroll = Gtk.ScrolledWindow(child=viewport, hscrollbar_policy=Gtk.PolicyType.NEVER)
        end = self.scroll.get_vadjustment()
        end.connect("value-changed", self.on_scrolled)
        end.connect("changed", self.on_grown)
        self.stack.add_named(self.scroll, "chat")
        self.append(self.stack)
        self.append(Adw.Clamp(child=self.build_composer(), maximum_size=820, margin_start=16, margin_end=16,
                              margin_bottom=16))

    # ---- parts

    def build_empty(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, valign=Gtk.Align.CENTER, margin_start=24,
                      margin_end=24)
        self.spinner = Adw.Spinner(width_request=36, height_request=36, margin_bottom=8)
        self.title = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        self.title.add_css_class("title-1")
        self.subtitle = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=56)
        self.subtitle.add_css_class("quiet")
        self.start = button("", style="pill suggested-action", clicked=self.on_start)
        self.start.set_halign(Gtk.Align.CENTER)
        self.start.set_margin_top(12)
        self.log = button("Show the log", style="pill flat", clicked=lambda: self.window.show_page("serve"))
        self.log.set_halign(Gtk.Align.CENTER)
        for child in (self.spinner, self.title, self.subtitle, self.start, self.log):
            box.append(child)
        return Gtk.ScrolledWindow(child=box, hscrollbar_policy=Gtk.PolicyType.NEVER)

    def build_composer(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.add_css_class("composer")
        self.edit_bar = Gtk.Box(margin_start=12, margin_end=4, visible=False)
        self.edit_bar.append(label("Editing an earlier message. Sending it replaces what followed.", "caption quiet",
                                   hexpand=True, wrap=True))
        self.edit_bar.append(button("Cancel", style="flat", clicked=self.cancel_edit))
        box.append(self.edit_bar)
        self.previews = Gtk.Box(spacing=8, margin_start=10, margin_top=6, visible=False)
        box.append(self.previews)

        self.entry = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False, top_margin=9, bottom_margin=5,
                                  left_margin=12, right_margin=12, hexpand=True)
        self.entry.update_property([Gtk.AccessibleProperty.LABEL], ["Message"])
        self.buffer = self.entry.get_buffer()
        self.buffer.connect("changed", lambda _: self.update_composer())
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.on_key)
        self.entry.add_controller(keys)
        self.entry.connect("paste-clipboard", self.on_paste)
        self.hint = label("", "quiet prose", margin_start=12, margin_top=9, valign=Gtk.Align.START, can_target=False,
                          ellipsize=Pango.EllipsizeMode.END)
        overlay = Gtk.Overlay(child=Gtk.ScrolledWindow(child=self.entry, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                                       propagate_natural_height=True, max_content_height=220))
        overlay.add_overlay(self.hint)
        box.append(overlay)

        tools = Gtk.Box(spacing=4, margin_start=4)
        self.attach = button(icon="mail-attachment-symbolic", tooltip="Add an image", style="flat circular",
                             clicked=self.on_attach)
        self.think = Gtk.ToggleButton(label="Think first", active=self.window.settings.think, valign=Gtk.Align.CENTER,
                                      tooltip_text="Let the model reason before it answers: slower, often better")
        self.think.add_css_class("flat")
        self.think.add_css_class("chip")
        self.think.connect("toggled", self.on_think)
        self.send_button = button(icon="go-up-symbolic", tooltip="Send (Enter)", style="circular suggested-action",
                                  clicked=self.on_send)
        self.stop_button = button(icon="media-playback-stop-symbolic", tooltip="Stop (Esc)", style="circular",
                                  clicked=self.stop)
        for child in (self.attach, self.think, Gtk.Box(hexpand=True), self.stop_button, self.send_button):
            tools.append(child)
        box.append(tools)
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", lambda _t, files, _x, _y: self.add_files(files.get_files()))
        self.add_controller(drop)
        return box

    # ---- state

    def refresh(self):
        """Follow the engine's state and the chosen model."""
        engine, chosen = self.window.engine, self.window.selected_model()
        state = engine.state
        name = engine.model.title if engine.model and state != "stopped" else chosen.title if chosen else ""
        self.spinner.set_visible(state in ("loading", "stopping"))
        self.start.set_visible(state in ("stopped", "failed"))
        self.log.set_visible(state in ("loading", "failed"))
        if state == "ready":
            title, text = f"Ask {name}", "It runs on this computer. Nothing you type leaves it."
        elif state == "loading":
            title, text = f"Loading {name}", "The first load of a model measures the computer too, and takes longer."
        elif state == "stopping":
            title, text = f"Ejecting {name}", ""
        elif state == "failed":
            title, text = f"{name} did not load", engine.problem[:1].upper() + engine.problem[1:]
        elif chosen:
            title, text = name, ("Most of it stays on the SSD, and is read as each token needs it." if chosen.experts
                                 else "It is small enough to run from memory.")
        else:
            title = "Run large models on this computer"
            text = "Most of a model's weights stay on the SSD, so it can be larger than your memory."
        self.title.set_label(title)
        self.subtitle.set_label(text)
        self.start.set_label(("Try again" if state == "failed" else "Load") if chosen else "Get a model")
        self.attach.set_visible(state == "ready" and engine.images)
        self.think.set_visible(state == "ready" and engine.can_think and engine.can_skip_thinking)
        self.update_composer()

    def update_composer(self):
        ready = self.window.engine.state == "ready"
        busy = self.answer is not None
        text = self.buffer.get_property("text")
        self.hint.set_visible(not text)
        self.hint.set_label("Message" if ready else "Load a model to start")
        self.send_button.set_sensitive(ready and not busy and bool(text.strip() or self.images))
        self.send_button.set_visible(not busy)
        self.stop_button.set_visible(busy)

    def context_used(self):
        """Tokens of the context the last answer left in use."""
        if self.answer and self.answer.context_used:
            return self.answer.context_used
        return self.used if self.chat.messages else 0

    used = 0

    def on_start(self):
        if self.window.selected_model():
            self.window.load_model(self.window.selected_model())
        else:
            self.window.show_page("models")

    # ---- conversation

    def open(self, chat):
        """Show CHAT; an answer being written to another one goes on."""
        if chat is not self.chat:
            self.used = 0
        self.chat, self.reply = chat, None
        self.cancel_edit()
        self.entry.grab_focus()  # first, or the focus selects the text of the first message
        self.rebuild()

    def rebuild(self):
        while child := self.messages.get_first_child():
            self.messages.remove(child)
        for i, message in enumerate(self.chat.messages):
            if message["role"] == "user":
                self.messages.append(Question(self, message))
            else:
                reply = Reply(self)
                reply.finish(message, i == len(self.chat.messages) - 1)
                self.messages.append(reply)
        if self.answering is self.chat:
            self.add_reply()
        self.stick = True
        self.stack.set_visible_child_name("chat" if self.chat.messages else "empty")

    def add_reply(self):
        self.reply = Reply(self)
        self.reply.follow(self.answer)
        self.messages.append(self.reply)

    def on_send(self):
        text = self.buffer.get_property("text").strip()
        if not self.send_button.get_sensitive() or not self.send_button.get_visible():
            return
        if self.editing in self.chat.messages:
            del self.chat.messages[self.chat.messages.index(self.editing):]
        self.editing = None
        self.edit_bar.set_visible(False)
        message = {"role": "user", "content": text}
        if self.images:
            message["images"] = self.images
        self.images = []
        self.show_previews()
        self.buffer.set_text("")
        self.chat.messages.append(message)
        self.ask()

    def ask(self):
        """Have the model answer the conversation as it stands."""
        window, engine = self.window, self.window.engine
        messages = self.chat.messages
        if not engine.images and any(m.get("images") for m in messages):
            messages = [{k: v for k, v in m.items() if k != "images"} for m in messages]
        think = window.settings.think if engine.can_think and engine.can_skip_thinking else None
        self.answering = self.chat
        self.answer = Answer(window.server(), messages, self.on_answer, window.settings.instructions, think)
        self.save(self.chat)
        self.rebuild()
        self.update_composer()
        self.answer.start()

    def save(self, chat, touch=True):
        try:
            self.window.chats.save(chat, touch)
        except OSError as error:
            self.window.toast(f"The chat could not be saved: {error}", timeout=6)
        self.window.rail.show_chats()

    def on_answer(self):
        """From the answer's thread: show what has arrived, once in a while however fast it comes."""
        if not self.update_waiting:
            self.update_waiting = True
            GLib.timeout_add(REDRAW, self.show_answer)

    def show_answer(self):
        self.update_waiting = False
        answer = self.answer
        if not answer:
            return False
        if not answer.done:
            if self.reply and self.answering is self.chat:
                self.reply.follow(answer)
            return False
        chat, self.answering, self.answer = self.answering, None, None
        if chat is self.chat:
            self.used = answer.context_used
        if chat in self.window.chats.items:  # it is not when it was deleted meanwhile
            chat.messages.append(answer.message())
            self.save(chat)
            if chat is not self.chat:
                self.window.toast(f"The answer in “{chat.name()}” is ready")
            elif self.reply:
                self.reply.finish(chat.messages[-1], True)
                self.reply = None
        self.update_composer()
        return False

    def stop(self):
        if self.answer:
            self.answer.stop()

    def regenerate(self):
        if self.window.engine.state != "ready":
            self.window.toast("Load a model first")
        elif self.answer:
            self.window.toast("The model is still answering")
        elif self.chat.messages and self.chat.messages[-1]["role"] == "assistant":
            self.chat.messages.pop()
            self.ask()

    def edit(self, message):
        if self.answer and self.answering is self.chat:
            self.window.toast("Stop the answer first")
            return
        self.editing = message
        self.images = list(message.get("images") or [])
        self.show_previews()
        self.buffer.set_text(message["content"])
        self.edit_bar.set_visible(True)
        self.entry.grab_focus()

    def cancel_edit(self):
        if self.editing:
            self.editing, self.images = None, []
            self.buffer.set_text("")
            self.show_previews()
        self.edit_bar.set_visible(False)

    # ---- message box

    def on_key(self, _controller, key, _code, modifiers):
        if key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not modifiers & Gdk.ModifierType.SHIFT_MASK:
            self.on_send()
            return True
        if key == Gdk.KEY_Escape and (self.answer or self.editing):
            self.stop() if self.answer else self.cancel_edit()
            return True
        return False

    def on_think(self, toggle):
        self.window.settings.think = toggle.get_active()
        self.window.settings.save()

    def on_attach(self):
        images = Gtk.FileFilter(name="Images")
        images.add_pixbuf_formats()
        dialog = Gtk.FileDialog(title="Add images", default_filter=images)

        def chosen(dialog, result):
            try:
                self.add_files(list(dialog.open_multiple_finish(result)))
            except GLib.Error:
                return

        dialog.open_multiple(self.window, None, chosen)

    def on_paste(self, entry):
        clipboard = entry.get_clipboard()
        formats = clipboard.get_formats()
        if formats.contain_gtype(GObject.TYPE_STRING) or not formats.contain_gtype(Gdk.Texture):
            return

        def done(clipboard, result):
            try:
                texture = clipboard.read_texture_finish(result)
            except GLib.Error:
                return
            stream = Gio.MemoryInputStream.new_from_bytes(texture.save_to_png_bytes())
            self.add_image(GdkPixbuf.Pixbuf.new_from_stream(stream, None))

        entry.stop_emission_by_name("paste-clipboard")
        if self.can_see():
            clipboard.read_texture_async(None, done)

    def can_see(self):
        if self.window.engine.state == "ready" and self.window.engine.images:
            return True
        self.window.toast("The loaded model takes no images. For one downloaded with its image file, turn on Image "
                          "input on the Server page", timeout=6)
        return False

    def add_files(self, files):
        if not self.can_see():
            return False
        for file in files:
            try:
                self.add_image(GdkPixbuf.Pixbuf.new_from_file(file.get_path() or "").apply_embedded_orientation())
            except GLib.Error:
                self.window.toast(f"{file.get_basename()} is not an image this app can read")
        return True

    def add_image(self, pixbuf):
        self.images = self.images + [image_url(pixbuf)]
        self.show_previews()

    def show_previews(self):
        while child := self.previews.get_first_child():
            self.previews.remove(child)
        for url in self.images:
            shown = picture(url, 72)
            if not shown:
                continue
            overlay = Gtk.Overlay(child=shown)
            remove = button(icon="window-close-symbolic", tooltip="Remove the image", style="circular osd",
                            clicked=lambda u=url: self.remove_image(u))
            remove.set_halign(Gtk.Align.END)
            remove.set_valign(Gtk.Align.START)
            overlay.add_overlay(remove)
            self.previews.append(overlay)
        self.previews.set_visible(bool(self.images))
        self.update_composer()

    def remove_image(self, url):
        self.images = [u for u in self.images if u != url]
        self.show_previews()

    # ---- scrolling

    def on_scrolled(self, end):
        self.stick = end.get_value() + end.get_page_size() >= end.get_upper() - 30

    def on_grown(self, end):
        if self.stick:
            end.set_value(end.get_upper() - end.get_page_size())
