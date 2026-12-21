# SPDX-License-Identifier: MIT
"""Conversations and the answers to them, over the server's OpenAI-compatible API. Nothing here touches GTK."""

import http.client
import json
import secrets
import socket
import threading
import time
from pathlib import Path

USER_AGENT = "InferSSD-Studio"  # system.client_name files the usage under Chat by it


class Chat:
    """One conversation. A message is a dictionary: role, content, and for an answer its thinking and figures."""

    def __init__(self, id_="", title="", messages=None, updated=0.0):
        self.id = id_ or time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
        self.title, self.messages, self.updated = title, messages or [], updated or time.time()

    def name(self):
        if self.title:
            return self.title
        first = next((m["content"] for m in self.messages if m["role"] == "user"), "")
        line = next((part.strip() for part in first.splitlines() if part.strip()), "")
        return line if len(line) <= 60 else line[:59].rstrip() + "…"

    def markdown(self):
        """The conversation as one Markdown text."""
        names = {"user": "You", "assistant": "Model"}
        return "\n\n".join(f"**{m.get('model') or names.get(m['role'], m['role'])}**\n\n{m['content']}"
                           for m in self.messages)


class Chats:
    """The saved conversations, newest first: a JSON file each in FOLDER."""

    def __init__(self, folder):
        self.folder, self.items = Path(folder), []
        for path in self.folder.glob("*.json"):
            try:
                data = json.loads(path.read_text())
                messages = [m for m in data["messages"] if m["role"] in ("user", "assistant")
                            and isinstance(m["content"], str)]
                self.items.append(Chat(path.stem, str(data.get("title") or ""), messages, float(data["updated"])))
            except (OSError, ValueError, KeyError, TypeError):
                continue  # a file this version cannot read stays where it is
        self.sort()

    def sort(self):
        self.items.sort(key=lambda c: -c.updated)

    def save(self, chat, touch=True):
        if touch:
            chat.updated = time.time()
        if chat not in self.items:
            self.items.append(chat)
        self.sort()
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"{chat.id}.json"
        part = path.with_suffix(".tmp")
        part.write_text(json.dumps({"title": chat.title, "updated": chat.updated, "messages": chat.messages},
                                   ensure_ascii=False))
        part.replace(path)

    def delete(self, chat):
        (self.folder / f"{chat.id}.json").unlink(missing_ok=True)
        if chat in self.items:
            self.items.remove(chat)


def api_messages(messages, instructions=""):
    """MESSAGES as the API takes them; an earlier answer's thinking is left out, as chat templates expect."""
    result = [{"role": "system", "content": instructions}] if instructions.strip() else []
    for message in messages:
        content = message["content"]
        if message.get("images"):
            content = [{"type": "image_url", "image_url": {"url": url}} for url in message["images"]]
            if message["content"]:
                content.append({"type": "text", "text": message["content"]})
        result.append({"role": message["role"], "content": content})
    return result


class Answer:
    """One streamed answer. ON_CHANGE is called from its thread after each piece and once more when DONE is set."""

    def __init__(self, server, messages, on_change, instructions="", think=None):
        self.server, self.on_change = server, on_change
        self.text = self.thinking = self.error = ""
        self.speed = self.tokens = 0
        self.progress = 0.0  # of reading the prompt, 0 to 1
        self.prompt_tokens = 0
        self.thought = 0.0  # seconds spent thinking
        self.context_used = 0
        self.stopped = self.done = self.cut = False
        self.connection = None
        self.body = {"model": server.model, "messages": api_messages(messages, instructions), "stream": True,
                     "timings_per_token": True, "return_progress": True}
        if think is not None:
            self.body["chat_template_kwargs"] = {"enable_thinking": think}
        self.started = time.monotonic()

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
        return self

    def stop(self):
        """End the answer where it is; closing the connection tells the server to stop too."""
        self.stopped = True
        connection = self.connection
        if connection and connection.sock:
            try:
                connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _run(self):
        try:
            self._stream()
        except (OSError, http.client.HTTPException, ValueError) as error:
            if not self.stopped:
                self.error = self.error or f"The connection to the model broke: {error}"
        finally:
            if self.connection:
                self.connection.close()
            self.done = True
            self.on_change()

    def _stream(self):
        headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        if self.server.api_key:
            headers["Authorization"] = f"Bearer {self.server.api_key}"
        # No timeout: a long prompt on a model read from the SSD can take many minutes before the first token.
        self.connection = http.client.HTTPConnection("127.0.0.1", self.server.port)
        self.connection.connect()
        if self.stopped:
            return
        self.connection.request("POST", "/v1/chat/completions", json.dumps(self.body), headers)
        response = self.connection.getresponse()
        if response.status != 200:
            self.error = error_text(response.read(), response.status)
            return
        finished = False
        for line in response:
            if self.stopped:
                return
            if line.startswith(b"error:"):
                self.error = error_text(line[6:], 0)
                return
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                return
            event = json.loads(data)
            if "error" in event:
                self.error = error_text(data, 0)
                return
            finished |= self._event(event)
            self.on_change()
        if not finished and not self.stopped:
            self.error = "The model stopped before it finished the answer; the log on the Server page may say why"

    def _event(self, event):
        """Take in one chunk; True when it ends the answer."""
        if progress := event.get("prompt_progress"):
            self.prompt_tokens = progress.get("total") or 0
            self.progress = (progress.get("processed") or 0) / self.prompt_tokens if self.prompt_tokens else 0.0
        if timings := event.get("timings"):
            self.tokens = timings.get("predicted_n") or 0
            self.speed = timings.get("predicted_per_second") or 0
            self.context_used = sum(timings.get(k) or 0 for k in ("cache_n", "prompt_n", "predicted_n"))
        ended = False
        for choice in (event.get("choices") or [])[:1]:
            delta = choice.get("delta") or {}
            if piece := delta.get("reasoning_content"):
                self.thinking += piece
            if piece := delta.get("content"):
                if not self.text and self.thinking:
                    self.thought = time.monotonic() - self.started
                self.text += piece
            if reason := choice.get("finish_reason"):
                ended, self.cut = True, reason == "length"
        return ended

    def message(self):
        """The answer as a conversation's message."""
        result = {"role": "assistant", "content": self.text, "model": self.server.model}
        for key, value in (("thinking", self.thinking), ("thought", round(self.thought, 1)), ("tokens", self.tokens),
                           ("speed", round(self.speed, 2)), ("stopped", self.stopped), ("cut", self.cut),
                           ("error", self.error)):
            if value:
                result[key] = value
        return result


def error_text(body, status):
    try:
        error = json.loads(body)
        error = error.get("error", error)
        text = error.get("message") if isinstance(error, dict) else str(error)
    except (ValueError, AttributeError):
        text = body.decode("utf-8", "replace").strip()[:300]
    if status == 401:
        return "The server did not accept the API key; reload the model to apply the one on the Server page"
    return text or f"The server answered with error {status}"
